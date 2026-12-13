"""Read-only assertions over events, open problems and check windows. Each is
a pure function returning a Finding; verify reads the inputs."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from harness.control import Problem
from harness.events import SETTLE_MARGIN, Event
from harness.windows import Window, holds_alarm
from lambdas.run_calendar.handler import REMINDERS_BEFORE_STOP, stop_after
from pipelines import scenario as plan

if TYPE_CHECKING:
    from harness.verify import RunKey, Verdict

REMINDER_SLACK = 1
# A first deploy raises one heartbeat ALARM, and with it one of the watchdog
# composite, before the watchdog runs.
FIRST_DEPLOY_ALARMS = ("-interlock-watchdog-heartbeat", "-interlock-component-watchdog")
FIRST_DEPLOY_GRACE = timedelta(minutes=30)
SED = "SENSOR_DEADLINE_EXPIRED"
UNJUDGED = ("pending", "excluded")


@dataclass(frozen=True)
class Finding:
    name: str
    ok: bool
    expected: str
    saw: str  # what failed; on success, what was judged, or empty


def _finding(name: str, expected: str, bad: Sequence[str], judged: str = "") -> Finding:
    return Finding(name, not bad, expected, "; ".join(bad) or judged)


def stop_at(k: RunKey) -> datetime:
    """When the run calendar stops a never key's reminders."""
    return plan.cutoff_at(k.template, k.feed, k.key).astimezone(UTC) + stop_after(k.template)


def no_config_invalid(events: Sequence[Event]) -> Finding:
    bad = sorted({e.pipeline or "an unnamed pipeline" for e in events if e.type == "CONFIG_INVALID"})
    return _finding("no_config_invalid", "no CONFIG_INVALID event", [f"CONFIG_INVALID for {p}" for p in bad])


def problems_cleared(problems: Sequence[Problem], verdicts: Sequence[Verdict], now: datetime) -> Finding:
    """An open problem passes on a key not judged (yet), or when it is a never
    key's SENSOR_DEADLINE_EXPIRED, stopped once its stop time has passed."""
    by_key = {(v.key.pipeline, v.key.key): v for v in verdicts}
    bad = []
    for p in problems:
        v = by_key.get((p.pipeline, p.run_key))
        if v is None or v.state in UNJUDGED:
            continue
        if p.type == SED and v.scenario == "never" and (p.stopped or now < stop_at(v.key) + SETTLE_MARGIN):
            continue
        bad.append(f"{p.pipeline} {p.run_key} {p.type} open since {p.first_seen.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}"
                   + ("" if p.stopped or p.type != SED else ", reminders not stopped"))
    return _finding("problems_cleared", "no open problem on a judged key but a never key's deadline", bad)


def reminders_bounded(events: Sequence[Event], verdicts: Sequence[Verdict], now: datetime) -> Finding:
    """SENSOR_DEADLINE_EXPIRED reminders of each never key past its stop time."""
    keys = _stopped_keys(verdicts, now)
    low, high = REMINDERS_BEFORE_STOP - REMINDER_SLACK, REMINDERS_BEFORE_STOP + REMINDER_SLACK
    counts = {k: sum(e.detail.get("problemType") == SED for e in _of(events, k, "ALERT_REMINDER")) for k in keys}
    bad = [f"{k.pipeline} {k.key}: {n} ALERT_REMINDER for {SED}" for k, n in counts.items() if not low <= n <= high]
    return _finding("reminders_bounded", f"{low} to {high} deadline reminders per never key", bad,
                    f"never keys judged: {len(keys)}")


def reminders_stopped_once(events: Sequence[Event], verdicts: Sequence[Verdict], now: datetime) -> Finding:
    keys = _stopped_keys(verdicts, now)
    bad = [f"{k.pipeline} {k.key}: {n} REMINDERS_STOPPED" for k in keys
           if (n := len(_of(events, k, "REMINDERS_STOPPED"))) != 1]
    return _finding("reminders_stopped_once", "one REMINDERS_STOPPED per never key past its stop time", bad,
                    f"never keys judged: {len(keys)}")


def no_unexpected_alarm(events: Sequence[Event], windows: Sequence[Window]) -> Finding:
    """Every alarm change is to OK, inside a check window naming the alarm, or
    the first ALARM of the heartbeat or of the watchdog composite within
    FIRST_DEPLOY_GRACE of the earliest event."""
    first_event = min((e.at for e in events), default=None)
    bad, seen = [], set()
    for e in sorted((e for e in events if e.type == "INFRA_ALARM"), key=lambda e: e.at):
        name, _, rest = e.message.partition(": ")
        state = rest.split(" ", 1)[0]
        if state == "OK" or holds_alarm(windows, name, e.at):
            continue
        if name.endswith(FIRST_DEPLOY_ALARMS) and state == "ALARM":
            first = name not in seen
            seen.add(name)
            if first and e.at <= first_event + FIRST_DEPLOY_GRACE:
                continue
        bad.append(f"{name} {state} at {e.at:%Y-%m-%dT%H:%M:%SZ}")
    return _finding("no_unexpected_alarm", "alarms OK outside check windows", bad)


def _stopped_keys(verdicts: Sequence[Verdict], now: datetime) -> list[RunKey]:
    return [v.key for v in verdicts
            if v.scenario == "never" and v.state not in UNJUDGED and now >= stop_at(v.key) + SETTLE_MARGIN]


def _of(events: Sequence[Event], k: RunKey, kind: str) -> list[Event]:
    return [e for e in events if (e.pipeline, e.run_key, e.type) == (k.pipeline, k.key, kind)]
