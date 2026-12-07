"""Writes each feed's scenario deliveries to the landing bucket, once each.

EventBridge invokes this every five minutes. A run writes the deliveries from
pipelines.scenario that fall due in its slot or the one before it, so a
delayed or failed slot is made up by the next run. Every write is a
conditional put (IfNoneMatch="*"): S3 refuses it when the object is already
there, so a repeated or overlapping run creates no new object and no new S3
notification, and each delivery reaches its consumer once. Interlock reads a
repeated write that passes the trigger as late data, so this matters.

The catch-up reaches back one slot because the tightest margin in the
scenario timings is 10 minutes (slow hourly data at H+1:40, cutoff at
H+1:50). Made up one slot late, a delivery still lands 5 minutes before the
next deadline; two slots late, it would race the cutoff.

Each delivery is one small JSON file. Its "complete" field is false for a
partial delivery, which must not pass the trigger once consumed, and true
for a complete one or a straggler; "date" and "hour" are local to the feed.
"""
import json
import logging
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import boto3
from botocore.exceptions import ClientError

from pipelines.scenario import Delivery, DstChange, deliveries, run_keys
from pipelines.timing import FEEDS, TIMINGS

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

SLOT = timedelta(minutes=5)
CATCH_UP = 2 * SLOT  # this slot and the one before
# How far after local midnight of its run date a delivery can land: hour 23
# of the hourly type plus its offset, or the daily CDR straggler at D+1 03:30.
# A slot looks back this many whole days for run dates with deliveries due.
REACH = max(timedelta(hours=23 if t.hourly else 0) + max(t.on_time, t.slow, t.late) for t in TIMINGS.values())
ROWS = {"partial": 6, "complete": 10, "straggler": 2}

# The S3 layout per sensor. The daily straggler is a late CDR file for the
# whole day, so it has no par_hour and never touches an hourly sensor.
LAYOUT = {
    "hourly-status": "raw/cdr/feed={feed}/par_day={ymd}/par_hour={hour}",
    "daily-status": "raw/cdr/feed={feed}/par_day={ymd}",
    "partner-file": "raw/partner/feed={feed}/par_day={ymd}",
    "cob_status": "raw/banking/feed={feed}/date={day}",
}


def lambda_handler(event: dict, context: object) -> dict:
    slot = datetime.fromisoformat(event["time"])  # the scheduled time, the same on a repeat
    if slot.tzinfo is None:
        raise ValueError(f"event time {event['time']!r} has no zone")
    return run(boto3.client("s3"), os.environ["S3_BUCKET"], slot)


def run(s3, bucket: str, slot: datetime) -> dict:
    written, already = [], 0
    for feed, d in due(slot - CATCH_UP, slot):
        key = object_key(feed, d)
        if _put_once(s3, bucket, key, _body(feed, d)):
            written.append(key)
        else:
            already += 1
    logger.info("slot %s: wrote %d, %d already written", slot.isoformat(), len(written), already)
    return {"written": written, "already": already}


def due(start: datetime, end: datetime) -> list[tuple[str, Delivery]]:
    """The deliveries in (start, end], in time order. The run dates of a
    feed whose plan reaches a DST change are skipped, with one log line per
    feed; its other dates and the other feeds carry on."""
    out = []
    for feed in FEEDS:
        zone = ZoneInfo(FEEDS[feed])
        first = start.astimezone(zone).date() - timedelta(days=REACH.days)
        skipped, reasons = [], []
        for n in range((end.astimezone(zone).date() - first).days + 1):
            day = first + timedelta(days=n)
            try:
                plan = [d for t in TIMINGS for k in run_keys(t, feed, day) for d in deliveries(t, feed, k)]
            except DstChange as err:
                skipped, reasons = [*skipped, day.isoformat()], [*reasons, str(err)]
                continue
            out += [(feed, d) for d in plan if start < d.at <= end]
        if skipped:
            logger.warning("feed %s: skipped run dates %s: %s", feed, ", ".join(skipped), "; ".join(reasons))
    return sorted(out, key=lambda fd: (fd[1].at, object_key(*fd)))


def object_key(feed: str, d: Delivery) -> str:
    sensor, _, run_key = d.sensor.partition("#")
    day, _, hour = run_key.partition("T")
    prefix = LAYOUT[sensor].format(feed=feed, ymd=day.replace("-", ""), hour=hour, day=day)
    return f"{prefix}/{d.kind}.json"


def _body(feed: str, d: Delivery) -> bytes:
    run_key = d.sensor.partition("#")[2]
    day, _, hour = run_key.partition("T")
    rows = [{"id": f"{feed}-{run_key}-{d.kind}-{n}", "value": n + 1} for n in range(ROWS[d.kind])]
    doc = {"feed": feed, "sensor": d.sensor, "kind": d.kind, "date": day, **({"hour": hour} if hour else {}),
           "complete": d.kind != "partial", "at": d.at.isoformat(), "rows": rows}
    return json.dumps(doc, sort_keys=True).encode()


def _put_once(s3, bucket: str, key: str, body: bytes) -> bool:
    """True when this call created the object, False when it was already there."""
    try:
        s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType="application/json", IfNoneMatch="*")
    except ClientError as err:
        if err.response["Error"]["Code"] == "PreconditionFailed":
            return False
        raise
    return True
