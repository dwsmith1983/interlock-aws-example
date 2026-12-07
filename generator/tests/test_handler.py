"""Tests for the feed generator: which deliveries a slot writes, where, and
that each is written once however often a slot runs or is missed."""
import json
import logging
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import ANY, Stubber

from generator import handler
from generator.handler import CATCH_UP, SLOT, lambda_handler, run
from pipelines.scenario import SCENARIOS, deliveries, run_keys, scenario
from pipelines.timing import FEEDS, MAX_LANDING_LAG, TIMINGS

BUCKET = "landing"
DAY = date(2026, 12, 8)  # no feed changes its clocks before March 2027

# Where each sensor's deliveries land, from the design's S3 layout.
LAYOUT = {
    "hourly-status": "raw/cdr/feed={feed}/par_day={ymd}/par_hour={hour}/{kind}.json",
    "daily-status": "raw/cdr/feed={feed}/par_day={ymd}/{kind}.json",
    "partner-file": "raw/partner/feed={feed}/par_day={ymd}/{kind}.json",
    "cob_status": "raw/banking/feed={feed}/date={day}/{kind}.json",
}


class FakeS3:
    """Keeps objects in a dict and honours IfNoneMatch="*" as S3 does."""

    def __init__(self):
        self.objects = {}

    def put_object(self, *, Bucket, Key, Body, ContentType, IfNoneMatch):
        assert (Bucket, ContentType, IfNoneMatch) == (BUCKET, "application/json", "*")
        if Key in self.objects:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.objects[Key] = json.loads(Body)


class FailsOnce(FakeS3):
    """Refuses its nth put once with the given error code."""

    def __init__(self, code, nth):
        super().__init__()
        self.code, self.nth, self.calls = code, nth, 0

    def put_object(self, **kwargs):
        self.calls += 1
        if self.calls == self.nth:
            raise ClientError({"Error": {"Code": self.code}}, "PutObject")
        super().put_object(**kwargs)


def path(feed, delivery):
    sensor, _, key = delivery.sensor.partition("#")
    day, _, hour = key.partition("T")
    return LAYOUT[sensor].format(feed=feed, ymd=day.replace("-", ""), hour=hour, day=day, kind=delivery.kind)


def find(template, wanted):
    """The first feed and run key on DAY playing the wanted scenario, with its plan."""
    return next((f, k, deliveries(template, f, k)) for f in FEEDS for k in run_keys(template, f, DAY)
                if scenario(template, f, k) == wanted)


def planned(start, end):
    """Every (feed, delivery) due in (start, end], worked out from the scenario module."""
    days = [DAY + timedelta(days=n) for n in range(-2, 2)]
    return [(f, d) for f in FEEDS for t in TIMINGS for day in days for k in run_keys(t, f, day)
            for d in deliveries(t, f, k) if start < d.at <= end]


@pytest.mark.parametrize("template", sorted(TIMINGS))
@pytest.mark.parametrize("wanted", SCENARIOS)
def test_each_delivery_lands_at_its_layout_path_in_its_slot(template, wanted):
    feed, key, plan = find(template, wanted)
    s3 = FakeS3()
    for d in plan:
        assert path(feed, d) not in s3.objects
        run(s3, BUCKET, d.at.astimezone(UTC))
        body = s3.objects[path(feed, d)]
        day, _, hour = key.partition("T")
        assert (body["feed"], body["sensor"], body["kind"], body["date"]) == (feed, d.sensor, d.kind, day)
        assert body.get("hour") == (hour or None)
        # A partial file must not pass the trigger; complete files and stragglers do.
        assert body["complete"] is (d.kind != "partial")
        assert body["rows"]


def test_a_repeated_slot_writes_nothing_new():
    s3 = FakeS3()
    slot = datetime(2026, 12, 8, 6, 5, tzinfo=UTC)
    first = run(s3, BUCKET, slot)
    objects = dict(s3.objects)
    second = run(s3, BUCKET, slot)
    assert first["written"]
    assert second == {"written": [], "already": len(first["written"])}
    assert s3.objects == objects


def test_a_missed_slot_is_caught_up_once_by_the_next():
    feed, _, (partial, _) = find("silver-cdr-hour", "slow")
    missed, s3 = partial.at.astimezone(UTC), FakeS3()
    assert path(feed, partial) in run(s3, BUCKET, missed + SLOT)["written"]
    assert path(feed, partial) not in run(s3, BUCKET, missed + 2 * SLOT)["written"]
    # The catch-up reaches back one slot only.
    assert path(feed, partial) not in run(FakeS3(), BUCKET, missed + 2 * SLOT)["written"]


@pytest.mark.parametrize("retry_after", [timedelta(0), SLOT], ids=["same slot", "next slot"])
def test_a_run_that_fails_partway_is_finished_once_by_the_next_run(retry_after):
    slot = datetime(2026, 12, 8, 6, 5, tzinfo=UTC)
    due = run(FakeS3(), BUCKET, slot)["written"]
    s3 = FailsOnce("InternalError", nth=3)
    with pytest.raises(ClientError):
        run(s3, BUCKET, slot)
    assert list(s3.objects) == due[:2]
    created = Counter(due[:2]) + Counter(run(s3, BUCKET, slot + retry_after)["written"])
    assert all(created[k] == 1 for k in due) and max(created.values()) == 1


@pytest.mark.parametrize(("wanted", "files"), [("never", 0), ("on-time", 1)])
def test_a_daily_never_date_gets_no_partner_file(wanted, files):
    feed, key, _ = find("silver-cdr-day", wanted)
    t, s3 = TIMINGS["silver-cdr-day"], FakeS3()
    for offset in (t.on_time, t.slow, t.late):
        run(s3, BUCKET, (datetime.fromisoformat(key) + offset).replace(tzinfo=ZoneInfo(FEEDS[feed])).astimezone(UTC))
    prefix = f"raw/partner/feed={feed}/par_day={key.replace('-', '')}/"
    assert len([k for k in s3.objects if k.startswith(prefix)]) == files


def test_an_event_time_without_a_zone_is_rejected():
    with pytest.raises(ValueError, match="no zone"):
        lambda_handler({"time": "2026-12-08T06:05:00"}, None)


def test_every_delivery_and_trigger_write_happens_once_over_a_day():
    s3, created = FakeS3(), Counter()
    slots = [datetime(2026, 12, 8, tzinfo=UTC) + n * SLOT for n in range(24 * 12)]
    for n, slot in enumerate(slots):
        if n % 7 == 3:
            continue  # missed: the next slot makes it up
        for _ in range(2 if n % 5 == 0 else 1):  # EventBridge sends some events twice
            created.update(run(s3, BUCKET, slot)["written"])
    due = planned(slots[0] - CATCH_UP, slots[-1])
    assert created == Counter(path(f, d) for f, d in due)
    trigger_writes = Counter(b["sensor"] for b in s3.objects.values() if b["complete"])
    assert trigger_writes == Counter(d.sensor for _, d in due if d.kind != "partial")


def test_a_feed_crossing_dst_is_skipped_with_one_log_line(caplog):
    # New York and Los Angeles change their clocks on 2027-03-14.
    with caplog.at_level(logging.WARNING, logger="generator.handler"):
        written = run(FakeS3(), BUCKET, datetime(2027, 3, 13, 12, 5, tzinfo=UTC))["written"]
    assert {k.split("feed=")[1].split("/")[0] for k in written} == {"tyo", "sin", "lon"}
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 2
    for feed, line in zip(("nyc", "lax"), lines, strict=True):
        assert f"feed {feed}" in line and "2027-03-13" in line and "2027-03-14" in line


def test_a_feed_keeps_its_run_dates_before_a_dst_change(caplog):
    # 00:05 on 2027-03-13 in New York: hour 23 of the 12th lands, the 13th has no plan.
    with caplog.at_level(logging.WARNING, logger="generator.handler"):
        written = run(FakeS3(), BUCKET, datetime(2027, 3, 13, 5, 5, tzinfo=UTC))["written"]
    assert any(k.startswith("raw/cdr/feed=nyc/par_day=20270312/par_hour=23/") for k in written)
    assert not any("feed=nyc/par_day=20270313" in k for k in written)
    assert len(caplog.records) == 1 and "feed nyc: skipped run dates 2027-03-13:" in caplog.records[0].getMessage()


def test_the_log_line_gives_every_skipped_date_its_reason(caplog):
    # Noon on 2027-03-14 in New York looks back to the 13th: both dates have no plan.
    with caplog.at_level(logging.WARNING, logger="generator.handler"):
        run(FakeS3(), BUCKET, datetime(2027, 3, 14, 16, 0, tzinfo=UTC))
    nyc = [r.getMessage() for r in caplog.records if "feed nyc" in r.getMessage()]
    assert len(nyc) == 1
    assert "so 2027-03-13 has no plan" in nyc[0] and "so 2027-03-14 has no plan" in nyc[0]


def test_only_a_dst_change_is_skipped(monkeypatch):
    def broken(*_):
        raise ValueError("not a DST change")

    monkeypatch.setattr(handler, "deliveries", broken)
    with pytest.raises(ValueError, match="not a DST change"):
        run(FakeS3(), BUCKET, datetime(2026, 12, 8, 6, 5, tzinfo=UTC))


@pytest.mark.parametrize("code", ["AccessDenied", "ConditionalRequestConflict"])
def test_other_s3_errors_are_raised(code):
    with pytest.raises(ClientError) as err:
        run(FailsOnce(code, nth=1), BUCKET, datetime(2026, 12, 8, 6, 5, tzinfo=UTC))
    assert err.value.response["Error"]["Code"] == code


def test_handler_puts_conditionally_and_counts_precondition_failed_as_written(monkeypatch):
    slot = datetime(2026, 12, 8, 6, 5, tzinfo=UTC)
    due = run(FakeS3(), BUCKET, slot)["written"]
    client = boto3.client("s3", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
    with Stubber(client) as stub:
        for n, key in enumerate(due):
            params = {"Bucket": BUCKET, "Key": key, "Body": ANY, "ContentType": "application/json",
                      "IfNoneMatch": "*"}
            if n == 0:
                stub.add_response("put_object", {}, params)
            else:
                stub.add_client_error("put_object", "PreconditionFailed", http_status_code=412,
                                      expected_params=params)
        monkeypatch.setattr(handler.boto3, "client", lambda service: client)
        monkeypatch.setenv("S3_BUCKET", BUCKET)
        result = lambda_handler({"time": "2026-12-08T06:05:00Z"}, None)
        stub.assert_no_pending_responses()
    assert result == {"written": due[:1], "already": len(due) - 1}


def test_a_made_up_slot_lands_inside_the_landing_lag_limit():
    # generator.tf: the next slot's run starts at most 60 s (Lambda event age)
    # plus 60 s (EventBridge retries) late and ends within its 60 s timeout.
    worst = SLOT + timedelta(seconds=60 + 60 + 60)
    assert worst < MAX_LANDING_LAG
