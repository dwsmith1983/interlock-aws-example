"""Daily sensor: daily-status#D passes once, when the last hour of D completes,
and the straggler's mark is the only repeat."""
import json
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from bronze_consumer.sensor import route, write
from generator.handler import _body, object_key
from lambdas.daily_sensor.handler import handle
from pipelines.scenario import DAILY_CDR, HOURLY, deliveries, run_keys, scenario
from pipelines.timing import FEEDS, TIMINGS

DAY = date(2026, 12, 8)  # no feed changes its clocks before March 2027; one feed per daily scenario
NOW = datetime(2026, 12, 9, 1, tzinfo=UTC)
# JOB_COMPLETED per hourly scenario: none for never, the run and its rerun for late.
COMPLETIONS = {"never": 0, "late": 2}


class Table:  # the control table, logging each update that went through; it has no put_item

    def __init__(self, table):
        self.table, self.writes, self.fail_in = table, [], None

    def update_item(self, **kw):
        if self.fail_in is not None:
            self.fail_in -= 1
            if self.fail_in < 0:
                self.fail_in = None
                raise ClientError({"Error": {"Code": "ThrottlingException"}}, "UpdateItem")
        out = self.table.update_item(**kw)
        data = self.table.get_item(Key=kw["Key"])["Item"]["data"]
        self.writes.append((kw["Key"]["SK"], data.get("all_hours_complete") is True))
        return out

    def row(self, feed, sk):
        return self.table.get_item(Key={"PK": f"PIPELINE#{DAILY_CDR}-{feed}", "SK": sk}).get("Item")


@pytest.fixture
def table(monkeypatch):
    for name, value in {"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x",
                        "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(name, value)
    with mock_aws():
        yield Table(boto3.resource("dynamodb").create_table(
            TableName="control", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("PK", "SK")]))


def completed(feed, run_key):
    """Interlock's JOB_COMPLETED for an hourly run key, as EventBridge delivers it."""
    return {"source": "interlock", "detail-type": "JOB_COMPLETED",
            "detail": {"pipelineId": f"{HOURLY}-{feed}", "date": run_key}}


def feed_for(daily):
    return next(f for f in FEEDS if scenario(DAILY_CDR, f, DAY.isoformat()) == daily)


@pytest.mark.parametrize("feed", FEEDS)
def test_daily_status_passes_once_and_the_straggler_once_more(table, feed):
    daily, sk = scenario(DAILY_CDR, feed, DAY.isoformat()), f"SENSOR#daily-status#{DAY}"
    done = [k for k in run_keys(HOURLY, feed, DAY) for _ in range(COMPLETIONS.get(scenario(HOURLY, feed, k), 1))]
    for k in reversed(done):  # out of order, reruns included
        handle(table, completed(feed, k), NOW)
    for d in deliveries(DAILY_CDR, feed, DAY.isoformat()):
        if d.kind == "straggler":
            assert write(table, route(object_key(feed, d)), json.loads(_body(feed, d)), d.at, d.at)
    for k in done:  # EventBridge delivers again
        handle(table, completed(feed, k), NOW)
    passing = [s for s, ok in table.writes if ok]
    assert passing == [sk] * {"never": 0, "late": 2}.get(daily, 1)
    # One write per hour, the first time it completes; nothing for a repeat.
    assert [s for s, ok in table.writes if not ok] == [sk] * len(set(done))
    item = table.row(feed, sk)
    cutoff = (datetime.combine(DAY, time()) + TIMINGS[DAILY_CDR].cutoff).replace(tzinfo=ZoneInfo(FEEDS[feed]))
    assert (item["data"]["date"], item["hours"], item["ttl"]) == (
        DAY.isoformat(), {k[-2:] for k in done}, int((cutoff + timedelta(days=9)).timestamp()))
    assert ("straggler" in item) == (daily == "late")


def test_the_passing_write_happens_once_when_a_retry_follows_its_failure(table):
    feed = feed_for("on-time")
    *first, last = run_keys(HOURLY, feed, DAY)
    for k in first:
        handle(table, completed(feed, k), NOW)
    table.fail_in = 1  # the hour write goes through, the passing write fails
    with pytest.raises(ClientError):
        handle(table, completed(feed, last), NOW)
    handle(table, completed(feed, last), NOW)  # Lambda's retry
    handle(table, completed(feed, last), NOW + timedelta(minutes=1))
    assert [ok for _, ok in table.writes] == [False] * 24 + [True]
    assert table.row(feed, f"SENSOR#daily-status#{DAY}")["data"] == {
        "date": DAY.isoformat(), "all_hours_complete": True, "updatedAt": int(NOW.timestamp() * 1000)}


def test_a_run_date_next_to_a_clock_change_is_skipped_and_logged(table, caplog):
    assert handle(table, completed("nyc", "2027-03-13T05"), NOW) == {"skipped": "2027-03-13T05"}
    assert table.writes == [] and "2027-03-13" in caplog.text


@pytest.mark.parametrize("pipeline, run_key", [
    (f"{HOURLY}-xyz", f"{DAY}T05"), (f"{HOURLY}-tyo", f"{DAY}"), (f"{HOURLY}-tyo", f"{DAY}T24"),
    (f"{HOURLY}-tyo", "2026-13-08T05")])
def test_an_event_that_names_no_hourly_run_key_raises(table, pipeline, run_key):
    event = {"detail": {"pipelineId": pipeline, "date": run_key}}
    with pytest.raises(ValueError):
        handle(table, event, NOW)
    assert table.writes == []
