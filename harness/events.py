"""Events table reads."""
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from boto3.dynamodb.conditions import Key


@dataclass(frozen=True)
class Event:
    pipeline: str  # pipelineId; INFRASTRUCTURE for alarms, "" when the event has none
    run_key: str  # the row's date, "" when it has none
    type: str
    at: datetime  # UTC, from timestamp (epoch ms)
    message: str
    detail: Mapping[str, object]
    criticality: str = ""  # the pipeline's level; INFRA_ALARM rows have none


# Partition keys besides the pipelines: CloudWatch alarms, and events with no pipeline ID.
EXTRA_KEYS = ("INFRASTRUCTURE", "")
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# The events a time causes (a watch window ending, a stop row) are in the table this long after it.
SETTLE_MARGIN = timedelta(minutes=15)
SINCE_FORM = "YYYY-MM-DDTHH:MM:SSZ"
SINCE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?Z")


class Table(Protocol):
    """A boto3 DynamoDB Table resource, or anything with its query()."""

    def query(self, **kwargs: Any) -> dict[str, Any]: ...


def parse_event(item: Mapping[str, object]) -> Event | None:
    """None for a row that is not an event, such as a Slack thread row."""
    if not item.get("eventType"):
        return None
    return Event(
        pipeline=str(item.get("pipelineId", "")),
        run_key=str(item.get("date", "")),
        type=str(item["eventType"]),
        at=EPOCH + timedelta(milliseconds=int(item["timestamp"])),
        message=str(item.get("message", "")),
        detail=detail if isinstance(detail := item.get("detail"), Mapping) else {},
        criticality=str(item.get("criticality", "")),
    )


def read_events(table: Table, pipelines: Iterable[str], since: datetime, until: datetime) -> list[Event]:
    """Events from since to until, both included. SK starts with the 13 digit
    millisecond time, so Slack thread rows (THREAD#...) never fall between."""
    low, high = str(_ms(since)), str(_ms(until) + 1)
    out = []
    for pipeline in pipelines:
        condition = Key("PK").eq(f"PIPELINE#{pipeline}") & Key("SK").between(low, high)
        for item in pages(table, KeyConditionExpression=condition):
            if (e := parse_event(item)) is not None:
                out.append(e)
    return out


def earliest_event(table: Table, pipelines: Iterable[str]) -> datetime | None:
    """The time of the first event row under any of the pipelines."""
    first = []
    for pipeline in pipelines:
        page = table.query(KeyConditionExpression=Key("PK").eq(f"PIPELINE#{pipeline}") & Key("SK").lt(":"),
                           Limit=1)
        first += [e.at for item in page["Items"] if (e := parse_event(item)) is not None]
    return min(first, default=None)


def parse_since(text: str, now: datetime) -> datetime | None:
    """None for an empty text. Raises ValueError, with the message to print,
    for a text not in SINCE_FORM or a time later than now."""
    if not text:
        return None
    if not SINCE_RE.fullmatch(text):
        raise ValueError(f"SINCE must be UTC in the form {SINCE_FORM}, not {text!r}")
    try:
        since = datetime.fromisoformat(text)
    except ValueError:  # a date that does not exist, such as month 13
        raise ValueError(f"SINCE must be UTC in the form {SINCE_FORM}, not {text!r}") from None
    if since > now:
        raise ValueError(f"SINCE {text} is later than now, {now:%Y-%m-%dT%H:%M:%SZ}")
    return since


def resolve_since(given: datetime | None, table: Table, pipelines: Iterable[str]) -> tuple[datetime | None, str]:
    """The given SINCE, else the earliest event (None in an empty table), and which it was."""
    if given is not None:
        return given, "given"
    return earliest_event(table, pipelines), "the earliest event"


def pages(table: Table, **query: Any) -> Iterator[dict[str, Any]]:
    while True:
        page = table.query(**query)
        yield from page["Items"]
        if "LastEvaluatedKey" not in page:
            return
        query["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _ms(t: datetime) -> int:
    return (t - EPOCH) // timedelta(milliseconds=1)
