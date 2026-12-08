"""Daily sensor: the daily CDR's trigger row, daily-status#D, built from the
hourly rollups of the same feed.

Interlock publishes JOB_COMPLETED when silver-cdr-hour-<feed> completes a run
key DThh, and EventBridge invokes this for each (daily_sensor.tf). The row's
hours set gets the hour; once it holds every hour of D (the scenario module's
run keys), data.all_hours_complete turns true, the write that passes the
trigger. Interlock reads a repeat of a passing write as late data, so:
- every write is an UpdateItem, so the consumer's straggler mark stays;
- the hour write needs the hour to be new: a rerun's JOB_COMPLETED, or a
  repeated event, writes nothing;
- the passing write needs the set full and the row not passing yet, so it
  happens once, also when a retry follows a failure between the two writes.
data holds the run date, local to the feed, and updatedAt in epoch ms; the
hours set sits outside it, where no rule reads it.
"""
import logging
import os
from datetime import UTC, date, datetime
from functools import cache

import boto3
from botocore.exceptions import ClientError

from pipelines.render import TEMPLATES
from pipelines.scenario import DAILY_CDR, HOURLY, DstChange, cutoff_at, run_keys
from pipelines.timing import TTL_AFTER_CUTOFF

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

TRIGGER = TEMPLATES[DAILY_CDR]["trigger"]  # daily-status, all_hours_complete
NAMES = {"#data": "data", "#hours": "hours"}


@cache
def _table():
    return boto3.resource("dynamodb").Table(os.environ["INTERLOCK_CONTROL_TABLE"])


def lambda_handler(event: dict, context: object) -> dict:
    return handle(_table(), event, datetime.now(UTC))


def handle(table, event: dict, now: datetime) -> dict:
    pipeline, run_key = event["detail"]["pipelineId"], event["detail"]["date"]
    feed = pipeline.removeprefix(f"{HOURLY}-")
    day, _, hour = run_key.partition("T")
    try:
        day_keys = run_keys(HOURLY, feed, date.fromisoformat(day))
    except DstChange as err:
        logger.warning("%s %r skipped: %s", pipeline, run_key, err)
        return {"skipped": run_key}
    if run_key not in day_keys:
        raise ValueError(f"{pipeline} completed {run_key!r}, not an hourly run key of {day}")
    key = {"PK": f"PIPELINE#{DAILY_CDR}-{feed}", "SK": f"SENSOR#{TRIGGER['key']}#{day}"}
    # Adding to an aware time moves its wall clock, as adding before the zone would.
    ttl = int((cutoff_at(DAILY_CDR, feed, day) + TTL_AFTER_CUTOFF).timestamp())
    added = _update(table, Key=key, ReturnValues="ALL_NEW",
                    UpdateExpression="SET #data = if_not_exists(#data, :data), #ttl = :ttl ADD #hours :hour",
                    ConditionExpression="NOT contains(#hours, :h)",
                    ExpressionAttributeNames={**NAMES, "#ttl": "ttl"},
                    ExpressionAttributeValues={":data": {"date": day, TRIGGER["field"]: False, "updatedAt": _ms(now)},
                                               ":ttl": ttl, ":hour": {hour}, ":h": hour})
    passed = False
    if added is None or len(added["Attributes"]["hours"]) == len(day_keys):
        passed = _update(table, Key=key, UpdateExpression="SET #data.#field = :true, #data.#updatedAt = :now",
                         ConditionExpression="size(#hours) = :all AND NOT #data.#field = :true",
                         ExpressionAttributeNames={**NAMES, "#field": TRIGGER["field"], "#updatedAt": "updatedAt"},
                         ExpressionAttributeValues={":true": True, ":now": _ms(now), ":all": len(day_keys)}) is not None
    logger.info("%s %s: hour %s, daily %s", pipeline, run_key, "added" if added else "already counted",
                "passes now" if passed else "unchanged")
    return {"sensor": key["SK"], "added": added is not None, "passed": passed}


def _update(table, **kw) -> dict | None:
    """The update's response, or None when its condition found it not to be made."""
    try:
        return table.update_item(**kw)
    except ClientError as err:
        if err.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return None
        raise


def _ms(t: datetime) -> int:
    return int(t.timestamp() * 1000)
