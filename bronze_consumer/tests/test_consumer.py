"""Feed consumer: the sensor row each landing file writes, and one passing
trigger write per delivery however often and in whatever order it arrives."""
import json
from datetime import UTC, date, datetime, timedelta
from urllib.parse import quote_plus

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from bronze_consumer.handler import handle
from generator.handler import _body, object_key
from pipelines.render import TEMPLATES
from pipelines.scenario import SCENARIOS, deliveries, run_keys, scenario
from pipelines.timing import MAX_LANDING_LAG, TIMINGS

BUCKET, TABLE = "landing", "control"
DAY = date(2026, 12, 8)  # no feed changes its clocks before March 2027
LAG = timedelta(seconds=30)  # how long after the S3 event the consumer runs


@pytest.fixture
def aws(monkeypatch):
    for name, value in {"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x",
                        "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(name, value)
    with mock_aws():
        s3 = boto3.client("s3")
        s3.create_bucket(Bucket=BUCKET)
        table = boto3.resource("dynamodb").create_table(
            TableName=TABLE, BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("PK", "SK")])
        yield s3, Recorder(table)


class Recorder:  # logs the sensor of each write that went through

    def __init__(self, table):
        self.table, self.writes = table, []

    def put_item(self, **kw):
        self.table.put_item(**kw)
        self.writes.append(kw["Item"]["SK"])

    def update_item(self, **kw):
        self.table.update_item(**kw)
        self.writes.append(kw["Key"]["SK"])

    def row(self, pk, sk):
        return self.table.get_item(Key={"PK": pk, "SK": sk}).get("Item")


def record(key, at):
    """S3's notification for key: the key URL-encoded, eventTime as 2026-12-08T09:00:00.000Z."""
    return {"eventTime": at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{at.microsecond // 1000:03d}Z",
            "s3": {"bucket": {"name": BUCKET}, "object": {"key": quote_plus(key, safe="/")}}}


def message(key, at, body=None):
    """One SQS message carrying S3's notification for key."""
    return {"messageId": f"{key}@{at.isoformat()}", "body": body or json.dumps({"Records": [record(key, at)]})}


def consume(aws, messages, at):
    s3, table = aws
    return handle({"Records": messages}, s3, table, lambda: at + LAG)


def land(aws, feed, d):
    """Lands one planned delivery as the generator writes it and consumes its notification."""
    key = object_key(feed, d)
    aws[0].put_object(Bucket=BUCKET, Key=key, Body=_body(feed, d))
    return consume(aws, [message(key, d.at)], d.at)


def passes(template, item):
    trigger = TEMPLATES[template]["trigger"]
    return item is not None and item["data"].get(trigger["field"]) == trigger["value"]


def find(template, wanted):
    return next((f, k) for f in ("tyo", "sin", "lon", "nyc", "lax") for k in run_keys(template, f, DAY)
                if scenario(template, f, k) == wanted)


@pytest.mark.parametrize("key, pk, sk, data", [
    ("raw/cdr/feed=tyo/par_day=20261208/par_hour=05/complete.json", "PIPELINE#silver-cdr-hour-tyo",
     "SENSOR#hourly-status#2026-12-08T05", {"date": "2026-12-08", "hour": "05", "complete": True, "rows": 1}),
    ("raw/partner/feed=lon/par_day=20261208/complete.json", "PIPELINE#silver-cdr-day-lon",
     "SENSOR#partner-file#2026-12-08", {"date": "2026-12-08", "complete": True, "rows": 1}),
    ("raw/banking/feed=nyc/date=2026-12-08/complete.json", "PIPELINE#banking-close-nyc",
     "SENSOR#cob_status#2026-12-08", {"date": "2026-12-08", "complete": True, "rows": 1}),
])
def test_each_landing_key_writes_its_sensor_row(aws, key, pk, sk, data):
    at = datetime(2026, 12, 7, 20, 0, tzinfo=UTC)
    kind = key.rpartition("/")[2].removesuffix(".json")
    body = {"feed": key.split("feed=")[1].split("/")[0], "sensor": sk.removeprefix("SENSOR#"), "kind": kind,
            "complete": kind != "partial", "at": at.isoformat(), "rows": [{"id": "r", "value": 1}]}
    aws[0].put_object(Bucket=BUCKET, Key=key, Body=json.dumps(body))
    assert consume(aws, [message(key, at)], at) == {"batchItemFailures": []}
    item = aws[1].row(pk, sk)
    assert item["data"] == {**data, "updatedAt": int((at + LAG).timestamp() * 1000)}


@pytest.mark.parametrize("template", sorted(TIMINGS))
def test_ttl_is_more_than_eight_days_after_the_cutoff(aws, template):
    feed, key = find(template, "on-time")
    d = deliveries(template, feed, key)[0]
    land(aws, feed, d)
    cutoff = (datetime.fromisoformat(key) + TIMINGS[template].cutoff).replace(tzinfo=d.at.tzinfo)
    item = aws[1].row(f"PIPELINE#{template}-{feed}", f"SENSOR#{d.sensor}")
    assert item["ttl"] == int((cutoff + timedelta(days=9)).timestamp())


@pytest.mark.parametrize("template", sorted(TIMINGS))
@pytest.mark.parametrize("wanted", SCENARIOS)
def test_a_passing_trigger_write_happens_once_per_delivery_however_often_it_arrives(aws, template, wanted):
    feed, key = find(template, wanted)
    plan, pk = deliveries(template, feed, key), f"PIPELINE#{template}-{feed}"
    trigger_sk = f"SENSOR#{TEMPLATES[template]['trigger']['key']}#{key}"
    if template == "silver-cdr-day":  # the daily-sensor Lambda owns this row until a straggler
        aws[1].table.put_item(Item={"PK": pk, "SK": trigger_sk, "data": {"date": key, "all_hours_complete": True}})
    passing = []
    # Each file in plan order, then all of them again, newest first: SQS
    # redelivery, S3's repeated notifications, and a partial after its complete.
    for d in [*plan, *reversed(plan)]:
        before = len(aws[1].writes)
        assert land(aws, feed, d) == {"batchItemFailures": []}
        if trigger_sk in aws[1].writes[before:] and passes(template, aws[1].row(pk, trigger_sk)):
            passing.append(d.kind)
    assert passing == [d.kind for d in plan if f"SENSOR#{d.sensor}" == trigger_sk and d.kind != "partial"]
    assert passes(template, aws[1].row(pk, trigger_sk)) == (wanted != "never" or template == "silver-cdr-day")


def test_a_straggler_waits_for_its_row_to_pass(aws):
    feed, key = find("banking-close", "late")
    complete, straggler = deliveries("banking-close", feed, key)
    msg_id = message(object_key(feed, straggler), straggler.at)["messageId"]
    assert land(aws, feed, straggler) == {"batchItemFailures": [{"itemIdentifier": msg_id}]}
    assert land(aws, feed, complete) == {"batchItemFailures": []}
    assert land(aws, feed, straggler) == {"batchItemFailures": []}
    item = aws[1].row(f"PIPELINE#banking-close-{feed}", f"SENSOR#{complete.sensor}")
    assert item["straggler"] == object_key(feed, straggler) and item["data"]["complete"] is True


def test_the_daily_straggler_rewrites_only_daily_status(aws):
    feed, key = find("silver-cdr-day", "late")
    straggler = deliveries("silver-cdr-day", feed, key)[-1]
    pk, sk = f"PIPELINE#silver-cdr-day-{feed}", f"SENSOR#daily-status#{key}"
    aws[1].table.put_item(Item={"PK": pk, "SK": sk, "data": {"date": key, "hours": 24, "all_hours_complete": True}})
    assert [land(aws, feed, straggler) for _ in range(2)] == [{"batchItemFailures": []}] * 2
    assert aws[1].writes == [sk]
    assert aws[1].row(pk, sk)["data"] == {"date": key, "hours": 24, "all_hours_complete": True,
                                          "updatedAt": int((straggler.at + LAG).timestamp() * 1000)}


# Landing late against the plan: within a slot, one lost generator slot
# (made up about 8 minutes late), and past the rule's limit.
@pytest.mark.parametrize("late", [120, 340, 601])
def test_banking_files_write_the_consumer_lag_the_validation_rule_reads(aws, late):
    feed, key = find("banking-close", "on-time")
    (d,) = deliveries("banking-close", feed, key)
    s3_key, landed = object_key(feed, d), d.at + timedelta(seconds=late)
    aws[0].put_object(Bucket=BUCKET, Key=s3_key, Body=_body(feed, d))
    consume(aws, [message(s3_key, landed)], landed)
    pk, sk = f"PIPELINE#banking-close-{feed}", f"SENSOR#consumer_lag#{key}"
    got = aws[1].row(pk, sk)
    rule = TEMPLATES["banking-close"]["rules"][0]
    assert (rule["key"], got["data"]["date"], got["data"][rule["field"]]) == ("consumer_lag", key, late)
    assert (late <= rule["value"]) == (timedelta(seconds=late) <= MAX_LANDING_LAG) == (late != 601)
    assert aws[1].writes == [sk, f"SENSOR#{d.sensor}"]
    # A redelivery 20 minutes later, and an older event after this one, leave the row.
    consume(aws, [message(s3_key, landed), message(s3_key, d.at)], landed + timedelta(minutes=20))
    assert aws[1].row(pk, sk) == got


def test_one_message_with_two_s3_records_writes_both(aws):
    feed, key = find("silver-cdr-hour", "slow")
    plan = deliveries("silver-cdr-hour", feed, key)  # partial, then complete
    for d in plan:
        aws[0].put_object(Bucket=BUCKET, Key=object_key(feed, d), Body=_body(feed, d))
    body = json.dumps({"Records": [record(object_key(feed, d), d.at) for d in plan]})
    assert consume(aws, [message("two", plan[-1].at, body)], plan[-1].at) == {"batchItemFailures": []}
    assert aws[1].writes == [f"SENSOR#{plan[0].sensor}"] * 2


def test_a_throttled_write_fails_its_message(aws):
    class Throttled:
        def put_item(self, **kw):
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "PutItem")

    feed, key = find("silver-cdr-hour", "on-time")
    (d,) = deliveries("silver-cdr-hour", feed, key)
    aws[0].put_object(Bucket=BUCKET, Key=object_key(feed, d), Body=_body(feed, d))
    msg = message(object_key(feed, d), d.at)
    assert handle({"Records": [msg]}, aws[0], Throttled(), lambda: d.at) == {
        "batchItemFailures": [{"itemIdentifier": msg["messageId"]}]}


def test_a_bad_message_fails_alone_and_the_s3_test_event_is_skipped(aws):
    d = deliveries("silver-cdr-hour", feed := "tyo", f"{DAY}T05")[0]
    good = object_key(feed, d)
    misplaced = good.replace("par_hour=05", "par_hour=06")  # its body names hour 05
    for k in (good, misplaced, "raw/other/x.json"):
        aws[0].put_object(Bucket=BUCKET, Key=k, Body=_body(feed, d))
    hour24 = good.replace("par_hour=05", "par_hour=24")  # its body names hour 24 too
    aws[0].put_object(Bucket=BUCKET, Key=hour24, Body=_body(feed, d).replace(b"T05", b"T24"))
    banking = deliveries("banking-close", feed, DAY.isoformat())[0]
    no_at = {k: v for k, v in json.loads(_body(feed, banking)).items() if k != "at"}
    aws[0].put_object(Bucket=BUCKET, Key=object_key(feed, banking), Body=json.dumps(no_at))
    test_event = message("", d.at, json.dumps({"Service": "Amazon S3", "Event": "s3:TestEvent"}))
    bad = [message(k, d.at) for k in ("raw/other/x.json", good.replace("feed=tyo", "feed=xyz"), misplaced,
                                      hour24, object_key(feed, banking))]
    result = consume(aws, [bad[0], message(good, d.at), test_event, *bad[1:]], d.at)
    assert result == {"batchItemFailures": [{"itemIdentifier": m["messageId"]} for m in bad]}
    assert aws[1].writes == [f"SENSOR#{d.sensor}"]

