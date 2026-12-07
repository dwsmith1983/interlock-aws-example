"""Times the pipeline configs and the scenarios share.

Each offset is wall time in the feed's zone, counted from the start of the run
date's period: hour H:00 for an hourly run date, local midnight for a daily
one. render.py turns the SLA, cutoff and watch window offsets into the config
fields, so moving a time here moves the config and the scenario plan together.

No pipeline sets postRun.rules, so none needs a sensorTimeout: the watch
window alone covers the late scenario.
"""
from dataclasses import dataclass
from datetime import timedelta

# The feeds and their zones. A feed's index in this order is its position in
# the scenario rotation.
FEEDS = {"tyo": "Asia/Tokyo", "sin": "Asia/Singapore", "lon": "Europe/London",
         "nyc": "America/New_York", "lax": "America/Los_Angeles"}

# How late a banking file may land against its plan (the consumer_lag rule).
# The generator makes up a lost slot about 8 minutes late (generator.tf);
# this is the 10 minute margin the scenario timings keep.
MAX_LANDING_LAG = timedelta(minutes=10)

# Interlock's sensor docs: a per-period row's ttl must be later than 8 days
# after its date's cutoff and the end of the watch window.
TTL_AFTER_CUTOFF = timedelta(days=9)


@dataclass(frozen=True)
class Timing:
    hourly: bool
    breach: timedelta  # sla.deadline
    expected_duration: timedelta  # the SLA warning comes this long before the breach
    cutoff: timedelta  # schedule.trigger.cutoff
    watch_window: timedelta  # postRun.watchWindow, counted from completion
    on_time: timedelta  # the last on-time input lands
    slow: timedelta  # held-back input lands, after the breach
    late: timedelta  # stragglers land after the run completed
    evaluation_window: timedelta | None = None  # schedule.evaluation.window, when not the 1h default


def _hm(hours: int, minutes: int = 0) -> timedelta:
    return timedelta(hours=hours, minutes=minutes)


TIMINGS = {
    # Hour H: on time by H+1:05, warning H+1:20, breach H+1:30, slow and late
    # data at H+1:40, cutoff H+1:50.
    "silver-cdr-hour": Timing(
        hourly=True, breach=_hm(1, 30), expected_duration=_hm(0, 10), cutoff=_hm(1, 50),
        watch_window=_hm(1), on_time=_hm(1, 5), slow=_hm(1, 40), late=_hm(1, 40),
    ),
    # Day D: partner file at D+1 00:30 (hour 23's rollup ends by 00:05),
    # warning 01:30, breach 02:00, slow partner file 02:15, cutoff 03:00, late
    # CDR file 03:30. One evaluation waits from hour 23's rollup for the
    # partner file until past the cutoff.
    "silver-cdr-day": Timing(
        hourly=False, breach=_hm(26), expected_duration=_hm(0, 30), cutoff=_hm(27),
        watch_window=_hm(4), on_time=_hm(24, 30), slow=_hm(26, 15), late=_hm(27, 30),
        evaluation_window=_hm(3, 15),
    ),
    # Day D: close marker 17:05, warning 17:45, breach 18:00, slow close marker
    # 18:10, back-dated transactions 18:40, cutoff 19:00.
    "banking-close": Timing(
        hourly=False, breach=_hm(18), expected_duration=_hm(0, 15), cutoff=_hm(19),
        watch_window=_hm(3), on_time=_hm(17, 5), slow=_hm(18, 10), late=_hm(18, 40),
    ),
}
