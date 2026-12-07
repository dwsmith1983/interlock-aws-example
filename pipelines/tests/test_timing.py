"""Contract between the timing constants and interlock's rules."""
from datetime import timedelta

import pytest

from pipelines.timing import TIMINGS

TYPES = sorted(TIMINGS)
MARGIN = timedelta(minutes=10)


@pytest.mark.parametrize("name", TYPES)
def test_on_time_completes_before_the_warning(name):
    t = TIMINGS[name]
    assert t.on_time + MARGIN <= t.breach - t.expected_duration


@pytest.mark.parametrize("name", TYPES)
def test_slow_lands_after_the_breach_and_before_the_cutoff(name):
    t = TIMINGS[name]
    assert t.breach + MARGIN <= t.slow
    assert t.slow + MARGIN <= t.cutoff


@pytest.mark.parametrize("name", TYPES)
def test_late_lands_after_completion_and_inside_the_watch_window(name):
    t = TIMINGS[name]
    # The window opens at completion, which is no earlier than on_time.
    assert t.on_time + MARGIN <= t.late
    assert t.late + MARGIN <= t.on_time + t.watch_window


def test_daily_cdr_waits_for_the_last_hourly_rollup():
    hour, day = TIMINGS["silver-cdr-hour"], TIMINGS["silver-cdr-day"]
    assert timedelta(hours=23) + hour.on_time <= day.on_time


def test_daily_cdr_evaluation_outlasts_the_slow_partner_file_and_the_cutoff():
    hour, day = TIMINGS["silver-cdr-hour"], TIMINGS["silver-cdr-day"]
    # The evaluation starts once hour 23 completes, no earlier than its on-time arrival.
    end = timedelta(hours=23) + hour.on_time + day.evaluation_window
    assert day.slow + MARGIN <= end
    assert day.cutoff + MARGIN <= end
