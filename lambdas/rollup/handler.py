"""Rollup: the job Interlock's lambda trigger runs for each template's
pipelines (pipelines/render.py names the functions, rollup.tf makes them).

With no payload configured, Interlock invokes it synchronously with its
default run object: pipelineId, date (the run key, local to the feed),
par_day, par_hour, scheduleId and runId. An error is a function error, which
Interlock records as JOB_FAILED and retries once (job.maxCodeRetries 1).
A run fails on a run key the scenario plan has no run for, on a fail-once
key's first attempt, and when a complete file the period needs is missing
(for a daily CDR day, every hour's and the partner file). Otherwise it
overwrites one output object from the period's landing files, the same bytes
for the same files. The hourly rollup audits its complete file against the
hourly-status row; the control table is only read, as a repeated passing
sensor write is late data.
"""
import json
import logging
import os
from datetime import date
from functools import cache

import boto3
from botocore.exceptions import ClientError

from pipelines.render import TEMPLATES
from pipelines.scenario import DAILY_CDR, HOURLY, fail_once_marker, run_keys, scenario
from pipelines.timing import FEEDS, TIMINGS

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# The landing prefixes of a period (generator/handler.py LAYOUT). A daily CDR
# day covers its par_hour directories and the daily straggler beside them.
INPUTS = {
    "silver-cdr-hour": ("raw/cdr/feed={feed}/par_day={ymd}/par_hour={hour}/",),
    "silver-cdr-day": ("raw/cdr/feed={feed}/par_day={ymd}/", "raw/partner/feed={feed}/par_day={ymd}/"),
    "banking-close": ("raw/banking/feed={feed}/date={day}/",),
}
TIER = {"silver-cdr-hour": "silver", "silver-cdr-day": "silver", "banking-close": "gold"}
AUDITED = TEMPLATES[HOURLY]["trigger"]  # hourly-status, complete


class FailOnce(Exception):
    """The first attempt of a fail-once run key."""


class AuditFailed(Exception):
    """The hourly complete file does not match its sensor row."""


class MissingInput(Exception):
    """A file the period needs has not landed."""


@cache
def _clients():
    return boto3.client("s3"), boto3.resource("dynamodb").Table(os.environ["INTERLOCK_CONTROL_TABLE"])


def lambda_handler(event: dict, context: object) -> dict:
    s3, table = _clients()
    return rollup(s3, table, os.environ["S3_BUCKET"], event)


def rollup(s3, table, bucket: str, event: dict) -> dict:
    template, feed, run_key = _job(event)
    pipeline = f"{template}-{feed}"
    marker = fail_once_marker(template, feed, run_key)
    if marker and _put_once(s3, bucket, f"markers/{pipeline}/{marker.replace('#', '/')}"):
        raise FailOnce(f"{pipeline} {run_key}: fail-once, so the first attempt fails")
    day, _, hour = run_key.partition("T")
    prefixes = [p.format(feed=feed, ymd=day.replace("-", ""), hour=hour, day=day) for p in INPUTS[template]]
    files = {key: _rows(s3, bucket, key) for p in prefixes for key in _keys(s3, bucket, p)}
    if missing := next((k for k in _required(template, feed, run_key, prefixes) if k not in files), None):
        raise MissingInput(f"{pipeline} {run_key}: {missing} has not landed")
    if template == HOURLY:
        _audit(table, pipeline, run_key, len(files[f"{prefixes[0]}complete.json"]))
    rows = [r for key in sorted(files) for r in files[key]]
    out = {"pipeline": pipeline, "run_key": run_key, "files": sorted(files), "rows": len(rows),
           "value_sum": sum(r["value"] for r in rows)}
    key = f"{TIER[template]}/{template}/feed={feed}/{run_key}.json"
    s3.put_object(Bucket=bucket, Key=key, Body=json.dumps(out, sort_keys=True).encode(),
                  ContentType="application/json")
    logger.info("%s %s: %d rows from %d files into %s", pipeline, run_key, len(rows), len(files), key)
    return {"output": key, "files": len(files), "rows": len(rows)}


def _job(event: dict) -> tuple[str, str, str]:
    """The template, feed and run key of a job the scenario plan has a run for."""
    pipeline, run_key = event.get("pipelineId"), event.get("date")
    template, _, feed = (pipeline or "").rpartition("-")
    if template not in TIMINGS or feed not in FEEDS or not isinstance(run_key, str):
        raise ValueError(f"job for pipeline {pipeline!r}, run key {run_key!r}: not a rollup pipeline and run key")
    if scenario(template, feed, run_key) == "never":
        raise ValueError(f"{pipeline} {run_key}: the scenario is never, so no run is planned")
    return template, feed, run_key


def _required(template: str, feed: str, run_key: str, prefixes: list[str]) -> list[str]:
    """The complete files a period needs: a daily CDR day's are every hour's
    and the partner file, the others' the one under their prefix."""
    if template != DAILY_CDR:
        return [f"{prefixes[0]}complete.json"]
    hours = [k.partition("T")[2] for k in run_keys(HOURLY, feed, date.fromisoformat(run_key))]
    return [*(f"{prefixes[0]}par_hour={h}/complete.json" for h in hours), f"{prefixes[1]}complete.json"]


def _keys(s3, bucket: str, prefix: str) -> list[str]:
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix)
    return [o["Key"] for page in pages for o in page.get("Contents", []) if o["Key"].endswith(".json")]


def _rows(s3, bucket: str, key: str) -> list[dict]:
    return json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())["rows"]


def _audit(table, pipeline: str, run_key: str, complete_rows: int) -> None:
    """The complete file's rows, as read here, against the rows the consumer
    counted from it on the hourly-status row."""
    sk = f"SENSOR#{AUDITED['key']}#{run_key}"
    item = table.get_item(Key={"PK": f"PIPELINE#{pipeline}", "SK": sk}, ConsistentRead=True).get("Item")
    data = (item or {}).get("data", {})
    if data.get(AUDITED["field"]) is not AUDITED["value"]:
        raise AuditFailed(f"{pipeline} {run_key}: no passing {AUDITED['key']} row")
    if int(data.get("rows", -1)) != complete_rows:
        raise AuditFailed(f"{pipeline} {run_key}: complete file has {complete_rows} rows, "
                          f"{AUDITED['key']} row counted {data.get('rows')}")


def _put_once(s3, bucket: str, key: str) -> bool:
    """True when this call created the object, False when it was already there."""
    try:
        s3.put_object(Bucket=bucket, Key=key, Body=b"", IfNoneMatch="*")
    except ClientError as err:
        if err.response["Error"]["Code"] == "PreconditionFailed":
            return False
        raise
    return True
