"""Events table reads, against a moto table loaded from the exported run."""
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from harness.events import (
    EXTRA_KEYS,
    earliest_event,
    parse_event,
    parse_since,
    read_events,
    resolve_since,
)
from harness.stack import names, pipeline_ids

FIXTURE = Path(__file__).parent / "fixtures" / "events.jsonl"
ROWS = [json.loads(line) for line in FIXTURE.read_text().splitlines()]
TYPED = [r for r in ROWS if "eventType" in r]
PIPELINES = (*pipeline_ids(), *EXTRA_KEYS)
SINCE = datetime(2026, 12, 9, 2, tzinfo=UTC)
UNTIL = datetime(2026, 12, 10, tzinfo=UTC)


def row(event_type, pipeline="silver-cdr-hour-lax"):
    return next(r for r in ROWS if r.get("eventType") == event_type and r["pipelineId"] == pipeline)


@pytest.fixture
def table(monkeypatch):
    for name, value in {"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x",
                        "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(name, value)
    with mock_aws():
        t = boto3.resource("dynamodb").create_table(
            TableName="events", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("PK", "SK")])
        for r in ROWS:
            t.put_item(Item=r)
        yield t


class Paged:
    """The table with every Query page cut to five items, counting the pages."""

    def __init__(self, table):
        self.table, self.pages = table, 0

    def query(self, **kwargs):
        self.pages += 1
        return self.table.query(Limit=5, **kwargs)


def test_fixture_rows_counted_and_scrubbed():
    text = FIXTURE.read_text()
    assert (len(ROWS), len(TYPED)) == (104, 93)
    assert set(re.findall(r"(?<!\d)\d{12}(?!\d)", text)) <= {"123456789012"}
    assert {r["channelId"] for r in ROWS if "channelId" in r} == {"C0000000000"}
    assert text.isascii()


def test_names_and_pipeline_ids():
    assert names("dev").events_table == "dev-interlock-events"
    assert names("dev").control_table == "dev-interlock-control"
    with pytest.raises(ValueError, match="environment"):
        names("Dev; rm")
    assert len(pipeline_ids()) == 15 and "banking-close-tyo" in pipeline_ids()


def test_parse_event_reads_the_exported_row_shape():
    e = parse_event(row("SENSOR_DEADLINE_EXPIRED"))
    assert (e.pipeline, e.run_key, e.type) == ("silver-cdr-hour-lax", "2026-12-08T18", "SENSOR_DEADLINE_EXPIRED")
    assert e.at == datetime(2026, 12, 9, 3, 52, 1, 552000, tzinfo=UTC)
    assert e.detail["source"] == "watchdog"
    assert parse_event({**row("SENSOR_DEADLINE_EXPIRED"), "detail": "not a map"}).detail == {}


def test_parse_event_keeps_an_infra_alarm_with_no_run_key():
    e = parse_event(row("INFRA_ALARM", "INFRASTRUCTURE"))
    assert (e.pipeline, e.run_key) == ("INFRASTRUCTURE", "")
    assert e.criticality == "" and parse_event(row("SLA_BREACH")).criticality == "high"
    assert e.message.startswith("dev-interlock-")


def test_parse_event_returns_none_for_a_slack_thread_row():
    thread = next(r for r in ROWS if r["SK"].startswith("THREAD#"))
    assert parse_event(thread) is None


def test_read_events_returns_no_thread_rows_and_all_93_typed_rows(table):
    events = read_events(table, PIPELINES, SINCE, UNTIL)
    assert len(events) == 93
    assert all(e.type for e in events)


def test_read_events_follows_pagination(table):
    paged = Paged(table)
    events = read_events(paged, PIPELINES, SINCE, UNTIL)
    assert len(events) == 93
    assert paged.pages > len(PIPELINES)


def test_read_events_keeps_only_the_time_range(table):
    since = datetime(2026, 12, 9, 3, 30, tzinfo=UTC)
    events = read_events(table, PIPELINES, since, UNTIL)
    assert len(events) == sum(r["timestamp"] >= since.timestamp() * 1000 for r in TYPED)
    assert min(e.at for e in events) >= since
    assert len(events) < 93


def test_read_events_includes_a_row_at_exactly_until(table):
    until = parse_event(row("SENSOR_DEADLINE_EXPIRED")).at
    events = read_events(table, PIPELINES, SINCE, until)
    assert max(e.at for e in events) == until
    assert "SENSOR_DEADLINE_EXPIRED" in {e.type for e in events}
    earlier = read_events(table, PIPELINES, SINCE, until - timedelta(milliseconds=1))
    assert "SENSOR_DEADLINE_EXPIRED" not in {e.type for e in earlier}


def test_earliest_event_is_the_first_alarm_row(table):
    assert earliest_event(table, PIPELINES) == datetime(2026, 12, 9, 3, 7, 28, tzinfo=UTC)


def test_parse_since_reads_utc_and_refuses_a_later_time():
    now = datetime(2026, 12, 9, 6, tzinfo=UTC)
    assert parse_since("", now) is None
    assert parse_since("2026-12-09T03:00:00Z", now) == datetime(2026, 12, 9, 3, tzinfo=UTC)
    with pytest.raises(ValueError, match="later than now"):
        parse_since("2026-12-09T07:00:00Z", now)
    with pytest.raises(ValueError, match="YYYY-MM-DDTHH:MM:SSZ"):
        parse_since("2026-12-09T03:00:00+09:00", now)
    with pytest.raises(ValueError, match="YYYY-MM-DDTHH:MM:SSZ"):
        parse_since("2026-13-01T00:00:00Z", now)


def test_resolve_since_defaults_to_the_earliest_event(table):
    given = datetime(2026, 12, 9, 4, tzinfo=UTC)
    assert resolve_since(given, table, PIPELINES) == (given, "given")
    assert resolve_since(None, table, PIPELINES) == (datetime(2026, 12, 9, 3, 7, 28, tzinfo=UTC), "the earliest event")
