"""make verify: the events table judged against the scenario plan, with
reads only. A run key is judged once its period began at or after SINCE and
its settle time has passed."""
import argparse
import logging
import os
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import TextIO
from zoneinfo import ZoneInfo

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from harness.events import EXTRA_KEYS, Event, earliest_event, read_events
from harness.stack import names, pipeline_ids
from pipelines import scenario as plan
from pipelines.timing import FEEDS, TIMINGS

log = logging.getLogger(__name__)

SETTLE_MARGIN = timedelta(minutes=15)
# The run calendar's first pass after apply plus two watchdog passes: a key's
# SLA warning must come later than this after its period begins.
CALENDAR_LAG = timedelta(minutes=70)
DEFECTS = frozenset({"RETRY_EXHAUSTED", "MANUAL_RERUN_REQUIRED", "VALIDATION_EXHAUSTED",
                     "RERUN_REJECTED", "INFRA_FAILURE", "SFN_TIMEOUT"})
RELEASED = "EVALUATION_RELEASED"
COMPARED = plan.TRACKED_EVENTS - DEFECTS - {RELEASED}
JUDGED = ("ok", "mismatch", "explained")
EXPLAINED = "fail-once marker was already used: an infra retry or a stack reset that kept the bucket"
UNCHECKED = "fail-once marker not checked"
RESULTS = ("OK", "MISMATCH", "NOT JUDGED")  # by exit code
SINCE_FORM = "YYYY-MM-DDTHH:MM:SSZ"
SINCE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?Z")


@dataclass(frozen=True)
class RunKey:
    template: str
    feed: str
    key: str

    @property
    def pipeline(self) -> str:
        return f"{self.template}-{self.feed}"


@dataclass(frozen=True)
class Verdict:
    key: RunKey
    scenario: str
    state: str  # ok | pending | mismatch | explained
    missing: Counter[str]
    extra: Counter[str]
    defects: Counter[str]
    released: int
    note: str


def _at(k: RunKey, offset: timedelta = timedelta()) -> datetime:
    day, _, hour = k.key.partition("T")
    wall = datetime.combine(date.fromisoformat(day), time(int(hour or 0))) + offset
    return wall.replace(tzinfo=ZoneInfo(FEEDS[k.feed])).astimezone(UTC)


def period_start(k: RunKey) -> datetime:
    return _at(k)


def warning_at(k: RunKey) -> datetime:
    t = TIMINGS[k.template]
    return _at(k, t.breach - t.expected_duration)


def settled_at(k: RunKey) -> datetime:
    return plan.cutoff_at(k.template, k.feed, k.key).astimezone(UTC) + TIMINGS[k.template].watch_window + SETTLE_MARGIN


def planned(since: datetime, now: datetime) -> list[RunKey]:
    """Run keys whose period began from since to now; a DST run date is logged and skipped."""
    keys = []
    for template in TIMINGS:
        for feed, zone in FEEDS.items():
            first, last = (t.astimezone(ZoneInfo(zone)).date() for t in (since, now))
            for day in (first + timedelta(days=i) for i in range((last - first).days + 1)):
                try:
                    found = [RunKey(template, feed, key) for key in plan.run_keys(template, feed, day)]
                except plan.DstChange as e:
                    log.warning("skipped %s-%s %s: %s", template, feed, day, e)
                    continue
                keys += [k for k in found if since <= period_start(k) <= now]
    return keys


def judge(k: RunKey, events: Sequence[Event], now: datetime, marker_used: bool | None = None) -> Verdict:
    """marker_used: the fail-once marker exists (True explains the key), is missing, or None: not checked."""
    s = plan.scenario(k.template, k.feed, k.key)
    if now < settled_at(k):
        return Verdict(k, s, "pending", Counter(), Counter(), Counter(), 0, "")
    types = Counter(e.type for e in events if (e.pipeline, e.run_key) == (k.pipeline, k.key))
    seen = Counter({t: n for t, n in types.items() if t in COMPARED})
    defects = Counter({t: n for t, n in types.items() if t in DEFECTS})
    expected = Counter(plan.expected_events(k.template, k.feed, k.key))
    missing, extra = expected - seen, seen - expected
    state, note = ("mismatch" if missing or extra or defects else "ok"), ""
    if s == "fail-once" and not defects and seen == Counter(plan.EXPECTED_EVENTS["on-time"]):
        if marker_used:
            state, note = "explained", EXPLAINED
        elif marker_used is None:
            note = UNCHECKED
    return Verdict(k, s, state, missing, extra, defects, types[RELEASED], note)


def verify(events: Sequence[Event], since: datetime, now: datetime) -> list[Verdict]:
    by_key = defaultdict(list)
    for e in events:
        by_key[e.pipeline, e.run_key].append(e)
    return [judge(k, by_key[k.pipeline, k.key], now) for k in planned(since, now)]


def _counts(c: Counter[str]) -> str:
    return ", ".join(f"{t} x{n}" for t, n in sorted(c.items()))


def report(verdicts: Sequence[Verdict], out: TextIO) -> int:
    """Exit code: 1 on any mismatch, else 2 when a template has no judged key, else 0."""
    judged = [v for v in verdicts if v.state in JUDGED]
    counts = Counter((v.key.template, v.scenario) for v in judged)
    print("judged keys by template and scenario", file=out)
    print(f"{'':<16}" + "".join(f"{s:>10}" for s in plan.SCENARIOS), file=out)
    for t in TIMINGS:
        print(f"{t:<16}" + "".join(f"{counts[t, s]:>10}" for s in plan.SCENARIOS), file=out)
    states = Counter(v.state for v in verdicts)
    print("  ".join(f"{s}: {states[s]}" for s in (*JUDGED, "pending")), file=out)
    for v in verdicts:
        name = f"{v.key.pipeline} {v.key.key} ({v.scenario})"
        if v.state == "mismatch":
            parts = (("missing", v.missing), ("extra", v.extra), ("defects", v.defects))
            print(f"MISMATCH {name}: " + "; ".join(f"{p} {_counts(c)}" for p, c in parts if c)
                  + (f" ({v.note})" if v.note else ""), file=out)
        elif v.state == "explained":
            print(f"EXPLAINED {name}: {v.note}", file=out)
    if released := [v for v in verdicts if v.released]:
        print("EVALUATION_RELEASED, counted but not a failure:", file=out)
        for v in released:
            print(f"  {v.key.pipeline} {v.key.key} x{v.released}", file=out)
    if unjudged := [t for t in TIMINGS if not any(counts[t, s] for s in plan.SCENARIOS)]:
        print("no judged keys yet for " + ", ".join(unjudged), file=out)
    code = 1 if states["mismatch"] else 2 if unjudged else 0
    print(f"RESULT: {RESULTS[code]}", file=out)
    return code


def _since(text: str) -> datetime:
    if not SINCE_RE.fullmatch(text):
        raise ValueError(text)
    return datetime.fromisoformat(text)


def main(argv: Sequence[str] | None = None, now: datetime | None = None) -> int:
    parser = argparse.ArgumentParser(description="Judges the events table against the scenario plan.")
    parser.add_argument("--environment", required=True)
    parser.add_argument("--since", default="", help=f"{SINCE_FORM}; the earliest event when empty")
    args = parser.parse_args(argv)
    try:
        since = _since(args.since) if args.since else None
    except ValueError:
        print(f"SINCE must be UTC in the form {SINCE_FORM}, not {args.since!r}", file=sys.stderr)
        return 2
    now = now or datetime.now(UTC)
    if since and since > now:
        print(f"SINCE {args.since} is later than now, {now:%Y-%m-%dT%H:%M:%SZ}", file=sys.stderr)
        return 2
    if not (region := os.environ.get("AWS_REGION")):
        print("AWS_REGION must be set", file=sys.stderr)
        return 2
    try:
        stack = names(args.environment)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    try:
        return _run(stack.events_table, region, since, now)
    except ClientError as e:
        print(f"AWS error: {e.response.get('Error', {}).get('Code', 'unknown')}", file=sys.stderr)
    except BotoCoreError as e:
        print(f"AWS error: {type(e).__name__}", file=sys.stderr)
    return 2


def _run(table_name: str, region: str, since: datetime | None, now: datetime) -> int:
    table = boto3.resource("dynamodb", region_name=region).Table(table_name)
    pipelines = (*pipeline_ids(), *EXTRA_KEYS)
    source = "given" if since else "the earliest event"
    if since is None and (since := earliest_event(table, pipelines)) is None:
        print(f"no events in {table_name}, nothing to judge")
        return 2
    print(f"SINCE {since:%Y-%m-%dT%H:%M:%SZ} ({source}), now {now:%Y-%m-%dT%H:%M:%SZ}")
    events = read_events(table, pipelines, since, now)
    verdicts = verify(events, since, now)
    keys = {(v.key.pipeline, v.key.key) for v in verdicts}
    stray = sum(e.type in DEFECTS and e.at >= since and (e.pipeline, e.run_key) not in keys for e in events)
    print(f"{stray} defect events at or after SINCE match no judged or pending key")
    return report(verdicts, sys.stdout)


if __name__ == "__main__":
    logging.basicConfig(format="%(message)s")
    sys.exit(main())
