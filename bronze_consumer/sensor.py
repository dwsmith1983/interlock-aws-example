"""The interlock sensor row each landing file writes, written so that a write
passing the trigger happens once per run key.

S3 and SQS deliver a file at least once, in any order, and interlock reruns
a completed date when a passing trigger write repeats. Every write is
conditional; a failed condition means the write was made or must not be:
- partial: only when there is no row;
- complete: only when there is none or it does not pass, so nothing turns a
  passing row back;
- straggler (the late scenario's one intended repeat): marks a passing row
  once. A row that does not pass yet raises, and SQS retries the file.

Banking files first write consumer_lag, read only by the validation rule:
how late the file landed in S3 against its plan ("at"), stamped with the S3
event time and replacing only an older event's row, so neither a
redelivery nor an SQS retry changes it.
"""
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from botocore.exceptions import ClientError

from pipelines.render import TEMPLATES
from pipelines.timing import FEEDS, TIMINGS

# Interlock's sensor docs: a per-period row's ttl must be later than 8 days
# after its date's cutoff and the end of the watch window.
TTL_AFTER_CUTOFF = timedelta(days=9)
STRAGGLER = "straggler"  # top-level marker, outside the data the rules read
LAG_SENSOR = "consumer_lag"
_KIND = r"(?P<kind>partial|complete|straggler)\.json"
_FEED = rf"feed=(?P<feed>{'|'.join(FEEDS)})"

# S3 key layout (generator/handler.py), pipeline type and sensor. The daily
# straggler sits beside the par_hour directories and never names an hour.
ROUTES = (
    (re.compile(rf"raw/cdr/{_FEED}/par_day=(?P<day>\d{{8}})/par_hour=(?P<hour>[01]\d|2[0-3])/{_KIND}"),
     "silver-cdr-hour", "hourly-status"),
    (re.compile(rf"raw/cdr/{_FEED}/par_day=(?P<day>\d{{8}})/(?P<kind>straggler)\.json"),
     "silver-cdr-day", "daily-status"),
    (re.compile(rf"raw/partner/{_FEED}/par_day=(?P<day>\d{{8}})/(?P<kind>complete)\.json"),
     "silver-cdr-day", "partner-file"),
    (re.compile(rf"raw/banking/{_FEED}/date=(?P<day>\d{{4}}-\d{{2}}-\d{{2}})/{_KIND}"),
     "banking-close", "cob_status"),
)


class NotPassingYet(Exception):
    """A straggler for a row that does not pass its trigger yet."""


@dataclass(frozen=True)
class Row:
    object_key: str
    template: str
    sensor: str  # with its period, e.g. hourly-status#2026-12-08T05
    feed: str
    day: date
    hour: str | None
    kind: str

    @property
    def key(self) -> dict:
        return {"PK": f"PIPELINE#{self.template}-{self.feed}", "SK": f"SENSOR#{self.sensor}"}

    @property
    def field(self) -> str:
        """The data field that passes: the trigger's for a trigger sensor."""
        trigger = TEMPLATES[self.template]["trigger"]
        return trigger["field"] if self.sensor.startswith(trigger["key"] + "#") else "complete"

    def ttl(self) -> int:
        start = datetime.combine(self.day, time(int(self.hour or 0)))
        cutoff = start + TIMINGS[self.template].cutoff
        return int((cutoff + TTL_AFTER_CUTOFF).replace(tzinfo=ZoneInfo(FEEDS[self.feed])).timestamp())

    def data(self, now: datetime) -> dict:
        """The run date, local to the feed as the key names it, and updatedAt in epoch ms."""
        out = {"date": self.day.isoformat(), "updatedAt": epoch_ms(now)}
        return {**out, "hour": self.hour} if self.hour else out


def route(object_key: str) -> Row:
    for pattern, template, sensor in ROUTES:
        if m := pattern.fullmatch(object_key):
            hour = m.groupdict().get("hour")
            day = date.fromisoformat(m["day"])
            period = f"{day.isoformat()}T{hour}" if hour else day.isoformat()
            return Row(object_key, template, f"{sensor}#{period}", m["feed"], day, hour, m["kind"])
    raise ValueError(f"no sensor row for S3 key {object_key!r}")


def check_body(row: Row, body: dict) -> None:
    """The file must describe the row its key names; a banking file also needs
    its planned time, with its zone, for consumer_lag."""
    want = {"feed": row.feed, "sensor": row.sensor, "kind": row.kind, "complete": row.kind != "partial"}
    got = {k: body.get(k) for k in want}
    if got != want or not isinstance(body.get("rows"), list):
        raise ValueError(f"{row.object_key}: body {got} does not match its key {want}")
    at = body.get("at")
    if row.template == "banking-close" and (not isinstance(at, str) or datetime.fromisoformat(at).tzinfo is None):
        raise ValueError(f"{row.object_key}: 'at' must be a time with its zone, not {at!r}")


def write(table, row: Row, body: dict, event_time: datetime, now: datetime) -> bool:
    """Writes the file's sensor row; False when its condition found the write
    already made or not to be made."""
    if row.template == "banking-close":
        _put_lag(table, row, datetime.fromisoformat(body["at"]), event_time)
    if row.kind == "straggler":
        return _mark_straggler(table, row, now)
    item = {**row.key, "data": {**row.data(now), row.field: row.kind == "complete", "rows": len(body["rows"])},
            "ttl": row.ttl()}
    args = {"ConditionExpression": "attribute_not_exists(#pk)", "ExpressionAttributeNames": {"#pk": "PK"}}
    if row.kind == "complete":
        args = {"ConditionExpression": "attribute_not_exists(#pk) OR NOT #data.#field = :true",
                "ExpressionAttributeNames": {"#pk": "PK", "#data": "data", "#field": row.field},
                "ExpressionAttributeValues": {":true": True}}
    return _conditional(lambda: table.put_item(Item=item, **args))


def _put_lag(table, row: Row, at: datetime, event_time: datetime) -> None:
    lag = replace(row, sensor=f"{LAG_SENSOR}#{row.day.isoformat()}")
    seconds = max(0, int((event_time - at).total_seconds()))
    _conditional(lambda: table.put_item(
        Item={**lag.key, "data": {**lag.data(event_time), "lag_seconds": seconds}, "ttl": lag.ttl()},
        ConditionExpression="attribute_not_exists(#pk) OR #data.#updatedAt < :event",
        ExpressionAttributeNames={"#pk": "PK", "#data": "data", "#updatedAt": "updatedAt"},
        ExpressionAttributeValues={":event": epoch_ms(event_time)}))


def _mark_straggler(table, row: Row, now: datetime) -> bool:
    try:
        table.update_item(
            Key=row.key, UpdateExpression="SET #straggler = :file, #data.#updatedAt = :now",
            ConditionExpression="attribute_not_exists(#straggler) AND #data.#field = :true",
            ExpressionAttributeNames={"#straggler": STRAGGLER, "#data": "data", "#updatedAt": "updatedAt",
                                      "#field": row.field},
            ExpressionAttributeValues={":file": row.object_key, ":now": epoch_ms(now), ":true": True},
            ReturnValuesOnConditionCheckFailure="ALL_OLD")
    except ClientError as err:
        if not _condition_failed(err):
            raise
        if STRAGGLER in err.response.get("Item", {}):
            return False
        raise NotPassingYet(f"{row.sensor} does not pass its trigger yet, so its straggler waits") from err
    return True


def _conditional(put) -> bool:
    try:
        put()
    except ClientError as err:
        if _condition_failed(err):
            return False
        raise
    return True


def _condition_failed(err: ClientError) -> bool:
    return err.response["Error"]["Code"] == "ConditionalCheckFailedException"


def epoch_ms(t: datetime) -> int:
    return int(t.timestamp() * 1000)
