"""Which scenario each feed plays for a run key, when its data lands, and the
Interlock events that should follow.

The generators write what deliveries() says is due, and make verify compares
the events table with expected_events(). Nothing here reads the clock or calls
AWS, so both always agree.

A run key is YYYY-MM-DD for the daily types and YYYY-MM-DDThh for the hourly
one, both local to the feed. Scenarios rotate across the feeds. A daily key
takes (feed index + day number) mod 5 over all five. The daily CDR scenario
owns its day, which sets the hourly rotation:
- on its never days, hours take (feed index + hour) mod 5 over all five, so
  hourly never hours fall only on those days;
- on other days, hours take (feed index + hour + day number) mod 4 over the
  four scenarios that land, so a feed's hour varies by day;
- hours 21 to 23 are on-time unless that day's scenario is never or slow;
- the daily late straggler rewrites only daily-status#D, never an hourly row.

DST: a feed's day of 23 or 25 hours raises ValueError, as does the day before
one (the plans reach into the next day). The demo stack is not expected to
span a clock change before March 2027.
"""
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from pipelines.timing import FEEDS, TIMINGS

SCENARIOS = ("on-time", "slow", "never", "late", "fail-once")
LANDING = tuple(s for s in SCENARIOS if s != "never")
HOURLY, DAILY_CDR = "silver-cdr-hour", "silver-cdr-day"
PINNED_HOURS = (21, 22, 23)

# The sensor its data lands on, and the one a straggler rewrites. The daily
# CDR's trigger, daily-status, is written as the hours complete; its plan is
# the partner file, which lands whole or not at all.
SENSORS = {
    HOURLY: ("hourly-status", "hourly-status"),
    DAILY_CDR: ("partner-file", "daily-status"),
    "banking-close": ("cob_status", "cob_status"),
}

# The events a run key should get, in their usual order. make verify compares
# counts per run key, not sequences: each type in TRACKED_EVENTS must appear as
# often as here; other types, such as JOB_TRIGGERED, are not compared.
EXPECTED_EVENTS = {
    "on-time": ("JOB_COMPLETED", "SLA_MET"),
    # The scheduled breach, then the verdict when the run ends after it.
    "slow": ("SLA_WARNING", "SLA_BREACH", "JOB_COMPLETED", "SLA_BREACH"),
    "never": ("SLA_WARNING", "SLA_BREACH", "SENSOR_DEADLINE_EXPIRED"),
    # Needs the Interlock fix that gives a date one SLA verdict, from its first
    # run. At 2d87b9e the rerun ends after the breach time and publishes a
    # second verdict, SLA_BREACH.
    "late": ("JOB_COMPLETED", "SLA_MET", "LATE_DATA_ARRIVAL", "RERUN_ACCEPTED", "JOB_COMPLETED"),
    # The orchestrator retries the failed lambda job once.
    "fail-once": ("JOB_FAILED", "JOB_COMPLETED", "SLA_MET"),
}
TRACKED_EVENTS = frozenset(e for events in EXPECTED_EVENTS.values() for e in events) | {
    "RETRY_EXHAUSTED", "MANUAL_RERUN_REQUIRED", "VALIDATION_EXHAUSTED", "EVALUATION_RELEASED",
    "RERUN_REJECTED", "INFRA_FAILURE", "SFN_TIMEOUT",
}

RUN_KEY_RE = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})(?:T([0-9]{2}))?")


class DstChange(ValueError):
    """A run date on, or the day before, a 23 or 25 hour day in the feed's zone."""


@dataclass(frozen=True)
class Delivery:
    """One sensor write, made exactly once. Interlock treats any repeat of a
    write that passes the trigger, on a finished date inside the watch window,
    as late data: LATE_DATA_ARRIVAL and a rerun. A partial write must fail the
    trigger; for banking it means transactions but no close marker yet."""

    at: datetime  # wall time in the feed's zone
    sensor: str  # sensor key with its period, e.g. hourly-status#2026-12-07T05
    # partial; complete (the trigger passes, or for the daily partner file its
    # exists rule does); straggler (after completion)
    kind: str


def hours_in_day(feed: str, day: date) -> int:
    zone = ZoneInfo(_zone(feed))
    start, end = (datetime.combine(d, time(), zone).astimezone(ZoneInfo("UTC")) for d in (day, day + timedelta(1)))
    return (end - start) // timedelta(hours=1)


def run_keys(template: str, feed: str, day: date) -> tuple[str, ...]:
    _check(template, feed)
    _check_dst(feed, day)
    if TIMINGS[template].hourly:
        return tuple(f"{day.isoformat()}T{h:02d}" for h in range(24))
    return (day.isoformat(),)


def scenario(template: str, feed: str, run_key: str) -> str:
    day, hour = _parse(template, feed, run_key)
    index = list(FEEDS).index(feed)
    if hour is None:
        return SCENARIOS[(index + day.toordinal()) % len(SCENARIOS)]
    daily = scenario(DAILY_CDR, feed, day.isoformat())
    if daily == "never":
        return SCENARIOS[(index + hour) % len(SCENARIOS)]
    if hour in PINNED_HOURS and daily != "slow":
        return "on-time"
    return LANDING[(index + hour + day.toordinal()) % len(LANDING)]


def deliveries(template: str, feed: str, run_key: str) -> tuple[Delivery, ...]:
    """The sensor writes due for a run key, in time order. The generator spreads
    a period's data over it; these are the points that decide the scenario."""
    s, t = scenario(template, feed, run_key), TIMINGS[template]
    day, hour = _parse(template, feed, run_key)
    start = datetime.combine(day, time(hour or 0))
    zone = ZoneInfo(FEEDS[feed])
    lands, straggles = SENSORS[template]

    def write(offset: timedelta, sensor: str, kind: str) -> Delivery:
        # Wall time first, then the zone: never a timedelta added to an aware time.
        return Delivery((start + offset).replace(tzinfo=zone), f"{sensor}#{run_key}", kind)

    plan = []
    if s in ("slow", "never") and template != DAILY_CDR:
        plan.append(write(t.on_time, lands, "partial"))
    if s == "slow":
        plan.append(write(t.slow, lands, "complete"))
    elif s != "never":
        plan.append(write(t.on_time, lands, "complete"))
    if s == "late":
        plan.append(write(t.late, straggles, "straggler"))
    return tuple(plan)


def expected_events(template: str, feed: str, run_key: str) -> tuple[str, ...]:
    return EXPECTED_EVENTS[scenario(template, feed, run_key)]


def cutoff_at(template: str, feed: str, run_key: str) -> datetime:
    """When the run key's cutoff passes, in the feed's zone."""
    day, hour = _parse(template, feed, run_key)
    return (datetime.combine(day, time(hour or 0)) + TIMINGS[template].cutoff).replace(tzinfo=ZoneInfo(FEEDS[feed]))


def fail_once_marker(template: str, feed: str, run_key: str) -> str | None:
    """The marker a rollup writes before failing its first attempt, keyed on the
    full run key so each fail-once hour fails once; None when the job succeeds."""
    return f"fail-once#{run_key}" if scenario(template, feed, run_key) == "fail-once" else None


def _check(template: str, feed: str) -> None:
    if template not in TIMINGS:
        raise ValueError(f"unknown pipeline type {template!r}, expected one of {sorted(TIMINGS)}")
    _zone(feed)


def _zone(feed: str) -> str:
    if feed not in FEEDS:
        raise ValueError(f"unknown feed {feed!r}, expected one of {sorted(FEEDS)}")
    return FEEDS[feed]


def _check_dst(feed: str, day: date) -> None:
    for d in (day, day + timedelta(1)):
        if (n := hours_in_day(feed, d)) != 24:
            raise DstChange(f"{feed} ({FEEDS[feed]}) has {n} hours on {d}: the scenario plan "
                            f"does not cover DST changes, so {day} has no plan")


def _parse(template: str, feed: str, run_key: str) -> tuple[date, int | None]:
    _check(template, feed)
    hourly = TIMINGS[template].hourly
    m = RUN_KEY_RE.fullmatch(run_key)
    try:
        if m is None or (m[2] is not None) != hourly or int(m[2] or 0) > 23:
            raise ValueError
        day, hour = date.fromisoformat(m[1]), int(m[2]) if hourly else None
    except ValueError:
        form = "YYYY-MM-DDThh" if hourly else "YYYY-MM-DD"
        raise ValueError(f"run key {run_key!r} for {template} must be {form}, local to the feed") from None
    _check_dst(feed, day)
    return day, hour
