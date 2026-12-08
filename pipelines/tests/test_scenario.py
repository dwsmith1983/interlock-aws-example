"""Tests for the scenario plan."""
from collections import Counter
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from pipelines.scenario import (
    EXPECTED_EVENTS,
    SCENARIOS,
    TRACKED_EVENTS,
    DstChange,
    cutoff_at,
    deliveries,
    expected_events,
    fail_once_marker,
    hours_in_day,
    run_keys,
    scenario,
)

FEED_ZONES = {"tyo": "Asia/Tokyo", "sin": "Asia/Singapore", "lon": "Europe/London",
              "nyc": "America/New_York", "lax": "America/Los_Angeles"}
TYPES = ["banking-close", "silver-cdr-day", "silver-cdr-hour"]
DAILY = ["banking-close", "silver-cdr-day"]
START = date(2026, 12, 7)  # no feed changes its clocks before March 2027
DAYS = [START + timedelta(days=i) for i in range(10)]


def keys(template, feed, days=DAYS):
    return [k for d in days for k in run_keys(template, feed, d)]


def find(template, wanted):
    """A (feed, run key) that plays the wanted scenario."""
    return next((f, k) for f in FEED_ZONES for k in keys(template, f) if scenario(template, f, k) == wanted)


def period_start(run_key):
    day, _, hour = run_key.partition("T")
    return datetime.fromisoformat(day) + timedelta(hours=int(hour or 0))


# Minutes of wall time after the period start, the sensor and the kind of write.
PLANS = {
    "silver-cdr-hour": {
        "on-time": [(65, "hourly-status", "complete")],
        "slow": [(65, "hourly-status", "partial"), (100, "hourly-status", "complete")],
        "never": [(65, "hourly-status", "partial")],
        "late": [(65, "hourly-status", "complete"), (100, "hourly-status", "straggler")],
        "fail-once": [(65, "hourly-status", "complete")],
    },
    "silver-cdr-day": {
        "on-time": [(1470, "partner-file", "complete")],
        "slow": [(1575, "partner-file", "complete")],
        "never": [],
        "late": [(1470, "partner-file", "complete"), (1650, "daily-status", "straggler")],
        "fail-once": [(1470, "partner-file", "complete")],
    },
    "banking-close": {
        "on-time": [(1025, "cob_status", "complete")],
        "slow": [(1025, "cob_status", "partial"), (1090, "cob_status", "complete")],
        "never": [(1025, "cob_status", "partial")],
        "late": [(1025, "cob_status", "complete"), (1120, "cob_status", "straggler")],
        "fail-once": [(1025, "cob_status", "complete")],
    },
}


@pytest.mark.parametrize("template", TYPES)
@pytest.mark.parametrize("wanted", SCENARIOS)
def test_every_scenario_for_every_type(template, wanted):
    feed, key = find(template, wanted)
    plan = deliveries(template, feed, key)
    start = period_start(key)
    got = [(int((d.at.replace(tzinfo=None) - start) / timedelta(minutes=1)), d.sensor, d.kind) for d in plan]
    assert got == [(m, f"{sensor}#{key}", kind) for m, sensor, kind in PLANS[template][wanted]]
    assert expected_events(template, feed, key) == EXPECTED_EVENTS[wanted]


def test_expected_events_table():
    assert EXPECTED_EVENTS == {
        "on-time": ("JOB_COMPLETED", "SLA_MET"),
        "slow": ("SLA_WARNING", "SLA_BREACH", "JOB_COMPLETED", "SLA_BREACH"),
        "never": ("SLA_WARNING", "SLA_BREACH", "SENSOR_DEADLINE_EXPIRED"),
        # Needs the Interlock fix that gives a date one SLA verdict, from its first run.
        "late": ("JOB_COMPLETED", "SLA_MET", "LATE_DATA_ARRIVAL", "RERUN_ACCEPTED", "JOB_COMPLETED"),
        "fail-once": ("JOB_FAILED", "JOB_COMPLETED", "SLA_MET"),
    }
    for events in EXPECTED_EVENTS.values():
        assert set(events) <= TRACKED_EVENTS
    assert {"MANUAL_RERUN_REQUIRED", "RETRY_EXHAUSTED", "EVALUATION_RELEASED"} <= TRACKED_EVENTS


@pytest.mark.parametrize("template", DAILY)
def test_daily_rotation_gives_each_feed_a_different_scenario_every_day(template):
    for d in DAYS:
        assert sorted(scenario(template, f, d.isoformat()) for f in FEED_ZONES) == sorted(SCENARIOS)


@pytest.mark.parametrize("feed", FEED_ZONES)
def test_every_hourly_scenario_plays_for_each_feed_within_five_days(feed):
    played = {scenario("silver-cdr-hour", feed, k) for k in keys("silver-cdr-hour", feed, DAYS[:5])}
    assert played == set(SCENARIOS)


@pytest.mark.parametrize("feed", FEED_ZONES)
def test_hourly_never_only_on_days_the_daily_cdr_never_lands(feed):
    for d in DAYS:
        hourly = Counter(scenario("silver-cdr-hour", feed, k) for k in run_keys("silver-cdr-hour", feed, d))
        if scenario("silver-cdr-day", feed, d.isoformat()) == "never":
            assert hourly["never"] > 0  # so all_hours_complete never flips
        else:
            assert hourly["never"] == 0


@pytest.mark.parametrize("feed", FEED_ZONES)
def test_last_three_hours_on_time_unless_the_day_is_never_or_slow(feed):
    last = {s: set() for s in SCENARIOS}
    for d in DAYS:
        daily = scenario("silver-cdr-day", feed, d.isoformat())
        last[daily] |= {scenario("silver-cdr-hour", feed, f"{d}T{h:02d}") for h in (21, 22, 23)}
    for daily in ("on-time", "late", "fail-once"):
        assert last[daily] == {"on-time"}, daily
    assert last["slow"] - {"on-time"}
    assert last["never"] - {"on-time"}


def test_daily_late_straggler_rewrites_only_the_daily_status():
    for feed in FEED_ZONES:
        for key in keys("silver-cdr-day", feed):
            stragglers = [d.sensor for d in deliveries("silver-cdr-day", feed, key) if d.kind == "straggler"]
            assert stragglers == ([f"daily-status#{key}"] if scenario("silver-cdr-day", feed, key) == "late" else [])


def test_hourly_straggler_rewrites_only_its_own_hour():
    for feed in FEED_ZONES:
        for key in keys("silver-cdr-hour", feed):
            for d in deliveries("silver-cdr-hour", feed, key):
                assert d.sensor == f"hourly-status#{key}"


# The wall time of an hourly on-time write (H+1:05) for key 2026-12-07T05, in UTC.
ON_TIME_UTC = {"tyo": "2026-12-06T21:05", "sin": "2026-12-06T22:05", "lon": "2026-12-07T06:05",
               "nyc": "2026-12-07T11:05", "lax": "2026-12-07T14:05"}


@pytest.mark.parametrize("feed", FEED_ZONES)
def test_wall_times_are_in_the_feed_zone(feed):
    plan = deliveries("silver-cdr-hour", feed, "2026-12-07T05")
    first = plan[0].at
    assert first.tzinfo == ZoneInfo(FEED_ZONES[feed])
    assert first.replace(tzinfo=None) == datetime(2026, 12, 7, 6, 5)
    assert first.astimezone(ZoneInfo("UTC")).replace(tzinfo=None) == datetime.fromisoformat(ON_TIME_UTC[feed])


def test_summer_wall_time_uses_daylight_offset():
    at = deliveries("banking-close", "lon", "2026-07-15")[0].at
    assert at.replace(tzinfo=None) == datetime(2026, 7, 15, 17, 5)
    assert at.utcoffset() == timedelta(hours=1)


def test_hourly_keys_are_local_hours_of_the_day():
    assert run_keys("silver-cdr-hour", "nyc", START) == tuple(f"2026-12-07T{h:02d}" for h in range(24))
    assert run_keys("banking-close", "nyc", START) == ("2026-12-07",)


@pytest.mark.parametrize("template, key", [
    ("silver-cdr-hour", "2026-12-07"), ("silver-cdr-hour", "2026-12-07T5"), ("silver-cdr-hour", "2026-12-07T24"),
    ("silver-cdr-day", "2026-12-07T05"), ("banking-close", "2026-13-01"), ("banking-close", "07-12-2026"),
    ("silver-cdr-hour", "2026-12-07T\u0660\u0665"),  # Arabic-Indic digits
])
def test_rejects_a_malformed_run_key(template, key):
    with pytest.raises(ValueError, match="run key"):
        scenario(template, "tyo", key)


def test_rejects_an_unknown_type_or_feed():
    with pytest.raises(ValueError, match="pipeline type"):
        scenario("gold-revenue", "tyo", "2026-12-07")
    with pytest.raises(ValueError, match="feed"):
        scenario("banking-close", "syd", "2026-12-07")


@pytest.mark.parametrize("feed, day, hours", [
    ("lon", date(2027, 3, 28), 23), ("lon", date(2026, 10, 25), 25), ("nyc", date(2027, 3, 14), 23),
    ("lax", date(2026, 11, 1), 25), ("tyo", date(2027, 3, 28), 24), ("sin", date(2026, 10, 25), 24),
])
def test_hours_in_day_follow_the_zone(feed, day, hours):
    assert hours_in_day(feed, day) == hours


@pytest.mark.parametrize("template", TYPES)
@pytest.mark.parametrize("feed, day", [  # each change day, and the day before it
    ("nyc", date(2027, 3, 14)), ("nyc", date(2027, 3, 13)), ("lon", date(2026, 10, 25)), ("lon", date(2026, 10, 24)),
])
def test_a_dst_change_raises_instead_of_guessing(template, feed, day):
    with pytest.raises(DstChange, match="DST"):
        run_keys(template, feed, day)
    key = f"{day}T05" if template == "silver-cdr-hour" else day.isoformat()
    with pytest.raises(DstChange, match="DST"):
        scenario(template, feed, key)
    scenario(template, "tyo", key)  # Tokyo keeps its clock


def test_fail_once_marker_is_keyed_on_the_full_run_key():
    hours = [k for k in keys("silver-cdr-hour", "tyo") if scenario("silver-cdr-hour", "tyo", k) == "fail-once"]
    markers = [fail_once_marker("silver-cdr-hour", "tyo", k) for k in hours]
    assert markers == [f"fail-once#{k}" for k in hours]
    assert len({k[:10] for k in hours}) < len(hours)  # several fail-once hours share a date
    feed, key = find("banking-close", "on-time")
    assert fail_once_marker("banking-close", feed, key) is None


# Literal vectors: 2026-12-07 is day 739957, daily index (feed index + 2) mod 5.
DAILY_VECTOR = {"tyo": "never", "sin": "late", "lon": "fail-once", "nyc": "on-time", "lax": "slow"}
HOURLY_VECTOR = {
    ("sin", "T05"): "fail-once", ("sin", "T23"): "on-time",  # late day: hour 23 pinned
    ("lax", "T05"): "late", ("lax", "T22"): "fail-once",  # slow day: (4 + hour + 739957) mod 4
}


@pytest.mark.parametrize("template", DAILY)
def test_daily_vector(template):
    assert {f: scenario(template, f, "2026-12-07") for f in FEED_ZONES} == DAILY_VECTOR


def test_hourly_vector():
    assert {(f, h): scenario("silver-cdr-hour", f, f"2026-12-07{h}") for f, h in HOURLY_VECTOR} == HOURLY_VECTOR


def test_deliveries_sit_on_the_five_minute_grid():
    for template in TYPES:
        for feed in FEED_ZONES:
            for key in keys(template, feed):
                for d in deliveries(template, feed, key):
                    assert d.at.minute % 5 == 0 and d.at.second == 0 and d.at.microsecond == 0


@pytest.mark.parametrize("template, feed, run_key, want", [
    ("silver-cdr-day", "lon", "2026-12-08", "2026-12-09T03:00:00+00:00"),
    ("silver-cdr-hour", "lon", "2026-12-08T23", "2026-12-09T00:50:00+00:00"),
    ("banking-close", "tyo", "2026-12-08", "2026-12-08T19:00:00+09:00"),
])
def test_cutoff_at_is_the_cutoff_in_the_feeds_zone(template, feed, run_key, want):
    assert cutoff_at(template, feed, run_key).isoformat() == want
