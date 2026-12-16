"""Run calendar: the control table rows an operator writes by hand.

- runs (hourly): RUN#<run key> for each pipeline and run key of the feed's
  local yesterday, today and tomorrow, so the watchdog schedules the SLA
  alerts and closes the key at its cutoff. A key whose cutoff has passed is
  left out, or the next pass would close it with SENSOR_DEADLINE_EXPIRED (a
  flood at deploy). A key is written a day or more before its warning, past
  the 6 hours Interlock needs, and the watchdog reads keys up to 2 UTC days
  ahead, past local tomorrow in any of the feeds' zones. A key whose trigger
  needed data due before the stack started (STACK_START, from terraform) is
  left out as well: the generator writes nothing due more than one slot
  before it first ran, so the key could never complete and would remind
  until stopped by hand.
- stops (every 5 minutes): STOP_REMINDERS#<run key>#SENSOR_DEADLINE_EXPIRED
  for a never run key, as an engineer would write it once a few reminders
  have gone out, since that problem never clears. The row has no ttl: the
  problem stays open, and its reminders resume once the row is gone.

Each row is a put on the condition that it is new, so a repeated run writes
nothing. A run date next to a DST change has no plan and is skipped.
"""
import logging
import os
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from functools import cache, partial
from zoneinfo import ZoneInfo

import boto3
from botocore.exceptions import ClientError

from pipelines.render import LEVELS, TEMPLATES
from pipelines.scenario import (
    DAILY_CDR,
    HOURLY,
    DstChange,
    cutoff_at,
    deliveries,
    run_keys,
    scenario,
)
from pipelines.timing import FEEDS, TIMINGS, TTL_AFTER_CUTOFF

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

DAYS = (-1, 0, 1)  # local to each feed; yesterday for keys whose cutoff falls today
REMINDERS_BEFORE_STOP = 2
STOP_EVERY = timedelta(minutes=5)  # the stops schedule in run_calendar.tf
STOPPED = "SENSOR_DEADLINE_EXPIRED"


@cache
def _table():
    return boto3.resource("dynamodb").Table(os.environ["INTERLOCK_CONTROL_TABLE"])


def lambda_handler(event: dict, context: object) -> dict:
    jobs = {"runs": partial(write_runs, start=_stack_start(os.environ.get("STACK_START", ""))), "stops": write_stops}
    return jobs[event["write"]](_table(), datetime.now(UTC))


def _stack_start(value: str) -> datetime:
    if not value:
        raise ValueError("STACK_START is not set")
    malformed = f"STACK_START must be an RFC 3339 UTC time such as 2026-12-08T17:30:00Z, not {value!r}"
    try:
        start = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(malformed) from None
    if start.utcoffset() != timedelta(0):
        raise ValueError(malformed)
    return start


def write_runs(table, now: datetime, start: datetime) -> dict:
    ahead = [k for k in _plan(now) if cutoff_at(*k) > now]
    keys = [k for k in ahead if _can_complete(k, start)]
    # Adding to an aware time moves its wall clock, as adding before the zone would.
    written = sum(_put_once(table, k, f"RUN#{k[2]}", ttl=int((cutoff_at(*k) + TTL_AFTER_CUTOFF).timestamp()))
                  for k in keys)
    logger.info("RUN# rows: wrote %d, %d already there, %d left out as due before the stack start %s",
                written, len(keys) - written, len(ahead) - len(keys), start.isoformat())
    return {"written": written, "already": len(keys) - written}


def write_stops(table, now: datetime) -> dict:
    """A never key's stop row goes in on any run at or after its time while
    the key is in the plan (to the end of the feed's local day after its run
    date); the put is conditional, so later runs write nothing, and a stalled
    schedule stops the reminders late rather than never.

    The stack start does not filter these. A never daily CDR key left out of
    the RUN# rows opens no problem, so its row stops nothing. On a stack that
    had RUN# rows before STACK_START was set, the same key may have one, and
    then it needs the stop."""
    due = [k for k in _plan(now) if scenario(*k) == "never" and now >= cutoff_at(*k) + stop_after(k[0])]
    written = sum(_put_once(table, k, f"STOP_REMINDERS#{k[2]}#{STOPPED}", by="run-calendar",
                            why="never scenario: no data comes for this run key") for k in due)
    logger.info("STOP_REMINDERS rows: wrote %d of %d due", written, len(due))
    return {"written": written}


def reminder(template: str) -> timedelta:
    """The reminder interval of the pipeline's level, "30m" or "2h" in the mapping."""
    value = LEVELS[TEMPLATES[template]["criticality"]]["reminder"]
    return timedelta(minutes=int(value[:-1]) * {"m": 1, "h": 60}[value[-1]])


def stop_after(template: str) -> timedelta:
    """How long after the cutoff a never key's reminders are stopped. The
    problem opens on the first watchdog pass after the cutoff and reminds an
    interval apart; this is halfway between the last reminder let through
    and the next."""
    return (REMINDERS_BEFORE_STOP + 0.5) * reminder(template)


def _plan(now: datetime) -> Iterator[tuple[str, str, str]]:
    for feed, zone in FEEDS.items():
        today = now.astimezone(ZoneInfo(zone)).date()
        for day in (today + timedelta(n) for n in DAYS):
            try:
                keys = [(t, feed, k) for t in TIMINGS for k in run_keys(t, feed, day)]
            except DstChange as err:
                logger.warning("feed %s: run date %s skipped: %s", feed, day, err)
                continue
            yield from keys


def _can_complete(key: tuple[str, str, str], start: datetime) -> bool:
    """False when the key's trigger needed a delivery due at or before the
    stack start. The daily CDR's trigger needs every hour of its day. A key
    with no complete delivery, a never hour or banking date, stays in."""
    template, feed, run_key = key
    if template == DAILY_CDR:
        hours = run_keys(HOURLY, feed, date.fromisoformat(run_key))
        return all(_can_complete((HOURLY, feed, k), start) for k in hours)
    return all(d.at > start for d in deliveries(*key) if d.kind == "complete")


def _put_once(table, key: tuple[str, str, str], sk: str, **attrs: object) -> bool:
    template, feed, _ = key
    try:
        table.put_item(Item={"PK": f"PIPELINE#{template}-{feed}", "SK": sk, **attrs},
                       ConditionExpression="attribute_not_exists(PK)")
    except ClientError as err:
        if err.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise
    return True
