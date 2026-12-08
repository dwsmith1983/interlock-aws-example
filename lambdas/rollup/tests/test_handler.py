"""Rollups: one output object per period, and a failed job on an unplanned
run key, a missing required file, an hourly audit mismatch, or a fail-once
key's first attempt."""
import json
from datetime import date, timedelta

import boto3
import pytest
from moto import mock_aws

from bronze_consumer.sensor import route, write
from generator.handler import _body, object_key
from lambdas.rollup import handler
from lambdas.rollup.handler import AuditFailed, FailOnce, lambda_handler, rollup
from pipelines.scenario import DAILY_CDR, HOURLY, deliveries, run_keys, scenario
from pipelines.timing import FEEDS

BUCKET = "landing"
DAY = date(2026, 12, 8)  # no feed changes its clocks before March 2027
TEMPLATES = (HOURLY, DAILY_CDR, "banking-close")


@pytest.fixture
def aws(monkeypatch):
    for name, value in {"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x", "AWS_DEFAULT_REGION": "us-east-1",
                        "S3_BUCKET": BUCKET, "INTERLOCK_CONTROL_TABLE": "control"}.items():
        monkeypatch.setenv(name, value)
    handler._clients.cache_clear()
    with mock_aws():
        s3 = boto3.client("s3")
        s3.create_bucket(Bucket=BUCKET)
        table = boto3.resource("dynamodb").create_table(
            TableName="control", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("PK", "SK")])
        yield s3, table
    handler._clients.cache_clear()


def keys_with(template, wanted, days=(DAY,)):
    return [(f, k) for d in days for f in FEEDS for k in run_keys(template, f, d) if scenario(template, f, k) == wanted]


def land(aws, template, feed, key, kinds=("partial", "complete")):
    """Lands the run key's planned files as the generator writes them, and
    returns their keys; an hourly file also writes its sensor row, as the
    consumer does."""
    s3, table = aws
    landed = [d for d in deliveries(template, feed, key) if d.kind in kinds]
    for d in landed:
        s3.put_object(Bucket=BUCKET, Key=object_key(feed, d), Body=_body(feed, d))
        if template == HOURLY:
            write(table, route(object_key(feed, d)), json.loads(_body(feed, d)), d.at, d.at)
    return [object_key(feed, d) for d in landed]


def prepare(aws, template, feed, key):
    """A run key's files; a daily CDR key also gets the hourly files of its day."""
    hours = run_keys(HOURLY, feed, date.fromisoformat(key)) if template == DAILY_CDR else ()
    return [k for hour in hours for k in land(aws, HOURLY, feed, hour)] + land(aws, template, feed, key)


def job(template, feed, key):
    """The event shape of runObject and InjectDateArgs in Interlock at the pinned ref."""
    day, _, hour = key.partition("T")
    return {"pipelineId": f"{template}-{feed}", "scheduleId": "cron", "date": key, "runId": "run-1",
            "par_day": day.replace("-", ""), **({"par_hour": hour} if hour else {})}


def run(aws, template, feed, key):
    return rollup(aws[0], aws[1], BUCKET, job(template, feed, key))


def get(aws, key):
    return aws[0].get_object(Bucket=BUCKET, Key=key)["Body"].read()


def objects(aws, prefix=""):
    return sorted(o["Key"] for o in aws[0].list_objects_v2(Bucket=BUCKET, Prefix=prefix).get("Contents", []))


def tier(template):
    return "gold" if template == "banking-close" else "silver"


@pytest.mark.parametrize("template", TEMPLATES)
def test_a_rerun_overwrites_the_one_output_object_with_the_same_bytes(aws, template):
    [(feed, key)] = keys_with(template, "slow")[:1]
    inputs = sorted(prepare(aws, template, feed, key))
    # The next period of the same feed, and the same period of another feed.
    day, _, hour = key.partition("T")
    later = f"{day}T{(int(hour) + 1) % 24:02d}" if hour else (date.fromisoformat(day) + timedelta(1)).isoformat()
    prepare(aws, template, feed, later)
    prepare(aws, template, next(f for f in FEEDS if f != feed), key)
    first = run(aws, template, feed, key)
    body = get(aws, first["output"])
    assert run(aws, template, feed, key) == first and get(aws, first["output"]) == body
    assert objects(aws, f"{tier(template)}/") == [first["output"]] == [f"{tier(template)}/{template}/feed={feed}/{key}.json"]
    rows = [r for k in inputs for r in json.loads(get(aws, k))["rows"]]
    assert json.loads(body) == {"pipeline": f"{template}-{feed}", "run_key": key, "files": inputs,
                                "rows": len(rows), "value_sum": sum(r["value"] for r in rows)}


def test_the_hourly_audit_fails_when_the_complete_file_and_its_sensor_row_disagree(aws):
    [(feed, key)] = keys_with(HOURLY, "on-time")[:1]
    land(aws, HOURLY, feed, key)
    complete = object_key(feed, deliveries(HOURLY, feed, key)[-1])
    doc = json.loads(get(aws, complete))
    aws[0].put_object(Bucket=BUCKET, Key=complete, Body=json.dumps({**doc, "rows": doc["rows"][:-1]}))
    with pytest.raises(AuditFailed, match="9 rows.* 10"):
        run(aws, HOURLY, feed, key)
    assert objects(aws, "silver/") == []


def test_the_hourly_audit_fails_without_a_passing_sensor_row(aws):
    [(feed, key)] = keys_with(HOURLY, "on-time")[:1]
    for d in deliveries(HOURLY, feed, key):
        aws[0].put_object(Bucket=BUCKET, Key=object_key(feed, d), Body=_body(feed, d))
    with pytest.raises(AuditFailed, match="no passing hourly-status row"):
        run(aws, HOURLY, feed, key)


@pytest.mark.parametrize("template, needle", [
    (HOURLY, "/complete.json"), (DAILY_CDR, "/par_hour=05/complete.json"), (DAILY_CDR, "raw/partner/"),
    ("banking-close", "/complete.json")])
def test_a_missing_required_file_fails_the_job(aws, template, needle):
    [(feed, key)] = keys_with(template, "on-time")[:1]
    missing = next(k for k in prepare(aws, template, feed, key) if needle in k)
    aws[0].delete_object(Bucket=BUCKET, Key=missing)
    with pytest.raises(handler.MissingInput, match=missing):
        run(aws, template, feed, key)
    assert objects(aws, f"{tier(template)}/") == []


@pytest.mark.parametrize("template", TEMPLATES)
def test_fail_once_fails_the_first_attempt_of_each_run_key_only(aws, template):
    keys = keys_with(template, "fail-once", days=(DAY, DAY + timedelta(1)))[:2]
    assert len(keys) == 2
    for feed, key in keys:
        prepare(aws, template, feed, key)
    for feed, key in keys:
        with pytest.raises(FailOnce):
            run(aws, template, feed, key)
    assert objects(aws, f"{tier(template)}/") == []
    for feed, key in keys:
        first = run(aws, template, feed, key)
        assert run(aws, template, feed, key) == first
    assert objects(aws, "markers/") == sorted(f"markers/{template}-{f}/fail-once/{k}" for f, k in keys)


@pytest.mark.parametrize("template", TEMPLATES)
def test_late_files_give_a_larger_output_on_the_rerun(aws, template):
    [(feed, key)] = keys_with(template, "late")[:1]
    prepare(aws, template, feed, key)
    first = json.loads(get(aws, run(aws, template, feed, key)["output"]))
    land(aws, template, feed, key, kinds=("straggler",))
    second = json.loads(get(aws, run(aws, template, feed, key)["output"]))
    assert second["rows"] > first["rows"] and len(second["files"]) == len(first["files"]) + 1


@pytest.mark.parametrize("event", [
    {"pipelineId": "silver-cdr-hour-tyo", "date": "2026-12-08"},  # a daily key for the hourly type
    {"pipelineId": "silver-cdr-day-tyo", "date": "2026-12-08T05"},
    {"pipelineId": "banking-close-tyo", "date": "08-12-2026"},
    {"pipelineId": "banking-close-nyc", "date": "2027-03-13"},  # the day before a US clock change has no plan
    {"pipelineId": "silver-cdr-hour-xyz", "date": "2026-12-08T05"},  # no such feed
    {"pipelineId": "bronze-cdr-tyo", "date": "2026-12-08"},  # no such type
    {"pipelineId": "banking-close-tyo"},  # no run key
    {},
    *(job(t, *keys_with(t, "never")[0]) for t in TEMPLATES),  # never keys have no complete data
])
def test_a_run_key_the_plan_does_not_have_fails_the_job_and_writes_nothing(aws, event):
    with pytest.raises(ValueError):
        rollup(aws[0], aws[1], BUCKET, event)
    assert objects(aws) == []


class Spy:  # the control table, recording each method the rollup calls

    def __init__(self, table):
        self.table, self.calls = table, set()

    def __getattr__(self, name):
        self.calls.add(name)
        return getattr(self.table, name)


def test_no_rollup_writes_to_the_control_table(aws):
    cases = [(t, *keys_with(t, s)[0]) for t in TEMPLATES for s in ("on-time", "late", "fail-once")]
    for template, feed, key in cases:
        prepare(aws, template, feed, key)
    before, spy = aws[1].scan()["Items"], Spy(aws[1])
    for template, feed, key in cases:
        for _ in range(2):  # a fail-once key's first attempt fails
            try:
                rollup(aws[0], spy, BUCKET, job(template, feed, key))
            except FailOnce:
                pass
    assert spy.calls == {"get_item"} and aws[1].scan()["Items"] == before


def test_the_handler_takes_its_bucket_and_table_from_the_environment(aws):
    [(feed, key)] = keys_with(HOURLY, "on-time")[:1]
    land(aws, HOURLY, feed, key)
    assert lambda_handler(job(HOURLY, feed, key), None)["output"] == f"silver/{HOURLY}/feed={feed}/{key}.json"
