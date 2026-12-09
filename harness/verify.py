"""make verify: the events table judged against the scenario plan, with
reads only. A run key is judged once its period began at or after SINCE and
its settle time has passed, unless a check window overlaps it. Assertions over
events, open problems and alarms follow the keys."""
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

from harness import assertions
from harness.control import open_problems
from harness.events import EXTRA_KEYS, SETTLE_MARGIN, Event, earliest_event, read_events
from harness.stack import Names, discover, names, pipeline_ids
from harness.windows import WINDOW_MARGIN, Window, read_windows
from pipelines import scenario as plan
from pipelines.timing import FEEDS, TIMINGS

log = logging.getLogger(__name__)

# The run calendar's first pass after apply plus two watchdog passes: a key's
# SLA warning must come later than this after its period begins.
CALENDAR_LAG = timedelta(minutes=70)
DEFECTS = frozenset({"RETRY_EXHAUSTED", "MANUAL_RERUN_REQUIRED", "VALIDATION_EXHAUSTED",
                     "RERUN_REJECTED", "INFRA_FAILURE", "SFN_TIMEOUT"})
RELEASED = "EVALUATION_RELEASED"
COMPARED = plan.TRACKED_EVENTS - DEFECTS - {RELEASED}
JUDGED = ("ok", "mismatch")
ACTIVE_LEAD = timedelta(minutes=10)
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
    state: str  # ok | pending | mismatch | excluded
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


def active(k: RunKey) -> tuple[datetime, datetime]:
    """When a check can change the key's events: from shortly before its first
    delivery (a daily CDR key's hours land all day, so from its period start)
    to its settle time, or for a never key to its reminders' stop time."""
    if k.template == plan.DAILY_CDR:
        start = period_start(k)
    else:
        start = plan.deliveries(k.template, k.feed, k.key)[0].at.astimezone(UTC) - ACTIVE_LEAD
    if plan.scenario(k.template, k.feed, k.key) == "never":
        return start, assertions.stop_at(k) + SETTLE_MARGIN + WINDOW_MARGIN
    return start, settled_at(k)


def excluded_by(k: RunKey, windows: Sequence[Window], now: datetime) -> Window | None:
    """The first window naming the key's pipeline whose span, plus the margin
    after it, overlaps the key's active interval; an open window runs to now."""
    start, end = active(k)
    return next((w for w in windows if (w.pipelines is None or k.pipeline in w.pipelines)
                 and w.start <= end and start <= (w.end or now) + WINDOW_MARGIN), None)


def judge(k: RunKey, events: Sequence[Event], now: datetime) -> Verdict:
    s = plan.scenario(k.template, k.feed, k.key)
    if now < settled_at(k):
        return Verdict(k, s, "pending", Counter(), Counter(), Counter(), 0, "")
    types = Counter(e.type for e in events if (e.pipeline, e.run_key) == (k.pipeline, k.key))
    seen = Counter({t: n for t, n in types.items() if t in COMPARED})
    defects = Counter({t: n for t, n in types.items() if t in DEFECTS})
    expected = Counter(plan.expected_events(k.template, k.feed, k.key))
    missing, extra = expected - seen, seen - expected
    state = "mismatch" if missing or extra or defects else "ok"
    return Verdict(k, s, state, missing, extra, defects, types[RELEASED], "")


def verify(events: Sequence[Event], since: datetime, now: datetime, windows: Sequence[Window] = ()) -> list[Verdict]:
    by_key = defaultdict(list)
    for e in events:
        by_key[e.pipeline, e.run_key].append(e)
    verdicts = []
    for k in planned(since, now):
        if w := excluded_by(k, windows, now):
            note = f"check window {w.check} from {w.start:%Y-%m-%dT%H:%M:%SZ}"
            verdicts.append(Verdict(k, plan.scenario(k.template, k.feed, k.key), "excluded",
                                    Counter(), Counter(), Counter(), 0, note))
            continue
        verdicts.append(judge(k, by_key[k.pipeline, k.key], now))
    return verdicts


def _counts(c: Counter[str]) -> str:
    return ", ".join(f"{t} x{n}" for t, n in sorted(c.items()))


def report(verdicts: Sequence[Verdict], out: TextIO, findings: Sequence[assertions.Finding] = (),
           windows: Sequence[Window] = ()) -> int:
    """Exit code: 1 on any mismatch or failed finding, else 2 when a template
    has no judged key or a check window is open, else 0."""
    judged = [v for v in verdicts if v.state in JUDGED]
    counts = Counter((v.key.template, v.scenario) for v in judged)
    print("judged keys by template and scenario", file=out)
    print(f"{'':<16}" + "".join(f"{s:>10}" for s in plan.SCENARIOS), file=out)
    for t in TIMINGS:
        print(f"{t:<16}" + "".join(f"{counts[t, s]:>10}" for s in plan.SCENARIOS), file=out)
    states = Counter(v.state for v in verdicts)
    print("  ".join(f"{s}: {states[s]}" for s in (*JUDGED, "pending", "excluded")), file=out)
    for v in verdicts:
        name = f"{v.key.pipeline} {v.key.key} ({v.scenario})"
        if v.state == "mismatch":
            parts = (("missing", v.missing), ("extra", v.extra), ("defects", v.defects))
            print(f"MISMATCH {name}: " + "; ".join(f"{p} {_counts(c)}" for p, c in parts if c)
                  + (f" ({v.note})" if v.note else ""), file=out)
        elif v.state == "excluded":
            print(f"EXCLUDED {name}: {v.note}", file=out)
    if released := [v for v in verdicts if v.released]:
        print("EVALUATION_RELEASED, counted but not a failure:", file=out)
        for v in released:
            print(f"  {v.key.pipeline} {v.key.key} x{v.released}", file=out)
    if unjudged := [t for t in TIMINGS if not any(counts[t, s] for s in plan.SCENARIOS)]:
        print("no judged keys yet for " + ", ".join(unjudged), file=out)
    for f in findings:
        ok = f"ok {f.name}" + (f" ({f.saw})" if f.saw else "")
        print(ok if f.ok else f"FAILED {f.name}: expected {f.expected}; saw {f.saw}", file=out)
    for w in (still_open := [w for w in windows if w.end is None]):
        print(f"a check window is open: {w.check} since {w.start:%Y-%m-%dT%H:%M:%SZ}", file=out)
    failed = states["mismatch"] or not all(f.ok for f in findings)
    code = 1 if failed else 2 if unjudged or still_open else 0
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
        return _run(stack, region, since, now)
    except ClientError as e:
        print(f"AWS error: {e.response.get('Error', {}).get('Code', 'unknown')}", file=sys.stderr)
    except BotoCoreError as e:
        print(f"AWS error: {type(e).__name__}", file=sys.stderr)
    except ValueError as e:  # a rollup with no bucket or table variable, a malformed window marker
        print(e, file=sys.stderr)
    return 2


def _run(stack: Names, region: str, since: datetime | None, now: datetime) -> int:
    session = boto3.Session(region_name=region)
    db, s3 = session.resource("dynamodb"), session.client("s3")
    bucket, control_name = discover(session.client("lambda"), stack)
    table, control = db.Table(stack.events_table), db.Table(control_name)
    pipelines = (*pipeline_ids(), *EXTRA_KEYS)
    source = "given" if since else "the earliest event"
    if since is None and (since := earliest_event(table, pipelines)) is None:
        print(f"no events in {stack.events_table}, nothing to judge")
        return 2
    print(f"SINCE {since:%Y-%m-%dT%H:%M:%SZ} ({source}), now {now:%Y-%m-%dT%H:%M:%SZ}")
    events, windows = read_events(table, pipelines, since, now), read_windows(s3, bucket)
    verdicts = verify(events, since, now, windows)
    keys = {(v.key.pipeline, v.key.key) for v in verdicts}
    stray = sum(e.type in DEFECTS and e.at >= since and (e.pipeline, e.run_key) not in keys for e in events)
    print(f"{stray} defect events at or after SINCE match no judged or pending key")
    findings = [assertions.no_config_invalid(events),
                assertions.problems_cleared(open_problems(control), verdicts, now),
                assertions.reminders_bounded(events, verdicts, now),
                assertions.reminders_stopped_once(events, verdicts, now),
                assertions.no_unexpected_alarm(events, windows)]
    return report(verdicts, sys.stdout, findings, windows)


if __name__ == "__main__":
    logging.basicConfig(format="%(message)s")
    sys.exit(main())
