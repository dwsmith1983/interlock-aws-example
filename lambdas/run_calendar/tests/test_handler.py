"""Run calendar: RUN# rows for run keys whose cutoff is ahead, and one
STOP_REMINDERS row per never run key once its reminders have gone out."""
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from lambdas.run_calendar import handler
from lambdas.run_calendar.handler import (
    REMINDERS_BEFORE_STOP,
    STOP_EVERY,
    lambda_handler,
    reminder,
    stop_after,
    write_runs,
    write_stops,
)
from pipelines.scenario import cutoff_at, run_keys, scenario
from pipelines.timing import FEEDS, TIMINGS

# tyo 10:15 and lon 01:15 on 12-08, lax 17:15 on 12-07; no clock change before March 2027.
NOW = datetime(2026, 12, 8, 1, 15, tzinfo=UTC)
PASS = timedelta(minutes=5)  # Interlock's watchdog schedule, the module default
GRACE = timedelta(minutes=1)  # a reminder may go out this early


class Table:  # the control table, logging each put that went through

    def __init__(self, table):
        self.table, self.writes = table, []

    def put_item(self, **kw):
        self.table.put_item(**kw)
        self.writes.append((kw["Item"]["PK"], kw["Item"]["SK"]))

    def items(self, prefix):
        return {(i["PK"], i["SK"]): i for i in self.table.scan()["Items"] if i["SK"].startswith(prefix)}


@pytest.fixture
def table(monkeypatch):
    for name, value in {"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x",
                        "AWS_DEFAULT_REGION": "us-east-1", "INTERLOCK_CONTROL_TABLE": "control"}.items():
        monkeypatch.setenv(name, value)
    with mock_aws():
        yield Table(boto3.resource("dynamodb").create_table(
            TableName="control", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("PK", "SK")]))


def ttl(template, feed, run_key):
    return int((cutoff_at(template, feed, run_key) + timedelta(days=9)).timestamp())


def test_run_rows_cover_local_yesterday_to_tomorrow_where_the_cutoff_is_ahead(table):
    assert write_runs(table, NOW) == {"written": len(table.writes), "already": 0}
    rows = table.items("RUN#")
    want = {(f"PIPELINE#{t}-{f}", f"RUN#{k}") for f, zone in FEEDS.items() for t in TIMINGS
            for n in (-1, 0, 1) for k in run_keys(t, f, NOW.astimezone(ZoneInfo(zone)).date() + timedelta(n))
            if cutoff_at(t, f, k) > NOW}
    assert set(rows) == want and len(table.writes) == len(want)
    for (pk, sk), item in rows.items():
        template, _, feed = pk.removeprefix("PIPELINE#").rpartition("-")
        assert item["ttl"] == ttl(template, feed, sk.removeprefix("RUN#"))
    hourly = {sk for pk, sk in rows if pk == "PIPELINE#silver-cdr-hour-tyo"}
    # 09's cutoff is 10:50 local, 08's was 09:50; tomorrow's hour 23 is the last.
    assert "RUN#2026-12-08T09" in hourly and "RUN#2026-12-08T08" not in hourly
    assert max(hourly) == "RUN#2026-12-09T23"
    # Yesterday's daily CDR closes at 03:00 today in London, its banking close at 19:00 yesterday.
    assert ("PIPELINE#silver-cdr-day-lon", "RUN#2026-12-07") in rows
    assert ("PIPELINE#banking-close-lon", "RUN#2026-12-07") not in rows


def test_run_dates_next_to_a_clock_change_get_no_rows(table, caplog):
    # US clocks go forward on 2027-03-14; the scenario module has no plan for it or the day before.
    write_runs(table, datetime(2027, 3, 13, 12, tzinfo=UTC))
    assert {pk.rpartition("-")[2] for pk, _ in table.writes} == {"tyo", "sin", "lon"}
    for feed in ("nyc", "lax"):
        for day in ("2027-03-13", "2027-03-14"):
            assert f"feed {feed}: run date {day} skipped" in caplog.text
    write_runs(table, datetime(2027, 3, 14, 12, tzinfo=UTC))
    assert {f"PIPELINE#silver-cdr-day-{f}" for f in ("nyc", "lax")} <= {
        pk for pk, sk in table.writes if sk.startswith("RUN#2027-03-15")}


def test_every_run_row_lies_in_the_watchdog_read_window(table):
    # Interlock reads RUN# keys from 8 days before to 2 days after its UTC date.
    for h in range(24):
        now, before = datetime(2026, 12, 8, h, tzinfo=UTC), len(table.writes)
        write_runs(table, now)
        new = {(pk, date.fromisoformat(sk[4:14])) for pk, sk in table.writes[before:]}
        assert all(now.date() - timedelta(8) <= d <= now.date() + timedelta(2) for _, d in new)
        if h == 15:  # Tokyo's midnight: its local tomorrow is UTC today + 2
            assert ("PIPELINE#silver-cdr-day-tyo", date(2026, 12, 10)) in new


def test_a_second_run_rewrites_nothing(table):
    first = write_runs(table, NOW)
    rows = table.items("RUN#")
    assert write_runs(table, NOW + timedelta(minutes=10)) == {"written": 0, "already": first["written"]}
    assert len(table.writes) == first["written"] and table.items("RUN#") == rows


@pytest.mark.parametrize("template", sorted(TIMINGS))
def test_the_stop_lands_after_the_last_reminder_let_through_and_before_the_next(template):
    every = reminder(template)
    # The problem opens on the first watchdog pass after the cutoff, and each
    # reminder goes out on the first pass at least an interval less the grace
    # after the one before, so at most one pass later than that.
    last_reminder = PASS + REMINDERS_BEFORE_STOP * (every - GRACE + PASS)
    first_held_back = (REMINDERS_BEFORE_STOP + 1) * (every - GRACE)
    # The row lands within one run of the stops schedule; the next pass reads it.
    assert last_reminder < stop_after(template)
    assert stop_after(template) + STOP_EVERY + PASS < first_held_back


def test_each_never_run_key_gets_one_stop_row_on_the_first_run_past_its_time(table):
    # From before the first stop for a never key of 12-08 (lax, 17:50 UTC) to after the last (16:00 next day).
    # The first run also catches up tyo's never keys of 12-07, whose stop times have passed.
    start = datetime(2026, 12, 8, 12, tzinfo=UTC)
    for n in range(30 * 12):
        now, before = start + n * STOP_EVERY, len(table.writes)
        write_stops(table, now)
        for pk, sk in table.writes[before:]:
            template, _, feed = pk.removeprefix("PIPELINE#").rpartition("-")
            run_key = sk.removeprefix("STOP_REMINDERS#").removesuffix("#SENSOR_DEADLINE_EXPIRED")
            assert scenario(template, feed, run_key) == "never"
            due = cutoff_at(template, feed, run_key) + stop_after(template)
            assert (n == 0 or now - STOP_EVERY < due) and due <= now
    assert len(table.writes) == len(set(table.writes))
    stops = table.items("STOP_REMINDERS#")
    never = {(f"PIPELINE#{t}-{f}", f"STOP_REMINDERS#{k}#SENSOR_DEADLINE_EXPIRED") for f in FEEDS for t in TIMINGS
             for k in run_keys(t, f, start.date()) if scenario(t, f, k) == "never"}
    assert never <= set(stops) and len(never) == 7  # lax: the daily CDR, banking and five hours
    for item in stops.values():
        assert item["by"] == "run-calendar" and item["why"]
        # A never key's problem stays open, and its reminders resume once the
        # stop row is gone, so the row has no ttl.
        assert "ttl" not in item


def test_a_stops_run_long_after_the_stop_time_still_writes_the_row_and_one_before_does_not(table):
    key = ("silver-cdr-hour", "lax", "2026-12-08T03")
    row = ("PIPELINE#silver-cdr-hour-lax", "STOP_REMINDERS#2026-12-08T03#SENSOR_DEADLINE_EXPIRED")
    at = cutoff_at(*key) + stop_after(key[0])
    assert scenario(*key) == "never"
    write_stops(table, at - timedelta(seconds=1))
    assert row not in table.writes
    write_stops(table, at + timedelta(hours=6))  # a stalled schedule
    assert row in table.writes


def test_the_handler_runs_the_job_its_rule_names(table, monkeypatch):
    class Clock(datetime):  # past the stop time of lax's never hour 03 on 12-08
        now = staticmethod(lambda tz: datetime(2026, 12, 8, 18, tzinfo=tz))

    monkeypatch.setattr(handler, "_table", lambda: table)
    monkeypatch.setattr(handler, "datetime", Clock)
    assert lambda_handler({"write": "stops"}, None)["written"] > 0
    assert {sk.partition("#")[0] for _, sk in table.writes} == {"STOP_REMINDERS"}
    before = len(table.writes)
    assert lambda_handler({"write": "runs"}, None)["written"] > 0
    assert {sk.partition("#")[0] for _, sk in table.writes[before:]} == {"RUN"}
    with pytest.raises(KeyError):
        lambda_handler({"write": "other"}, None)


def test_a_failed_write_raises(table):
    class Throttled:
        def put_item(self, **kw):
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "PutItem")

    with pytest.raises(ClientError):
        write_runs(Throttled(), NOW)
