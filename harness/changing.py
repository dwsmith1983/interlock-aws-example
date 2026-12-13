"""Checks that change the live stack, run only with CONFIRM=1. Each changes it
inside window(), which records the prior state before the first change and
puts it back however the check ends; make check-restore does so from
harness/open.json alone after a kill."""
import json
import signal
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from harness.env import Env, Result
from harness.events import read_events
from harness.readonly import ALARM_TIME_TOLERANCE, match_transitions
from harness.stack import discover
from harness.windows import CLOSED_PREFIX, OPEN_KEY, Window

Restore = Callable[[Env, Mapping[str, object]], None]
RESTORE_HINT = "run make check-restore CONFIRM=1"
THROTTLE = "throttled-alerts"
WAIT = timedelta(minutes=6)  # for an alert to arrive while the dispatcher is at 0
RETURN = timedelta(minutes=4)  # the 180 s visibility timeout and a minute: a throttled receive hands the alert back
EVERY = timedelta(seconds=30)
DRAIN = timedelta(minutes=15)
DRAIN_EVERY = timedelta(minutes=1)  # approximate counts lag about a minute
QUEUED = ("ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible")
CUT_OFF = (ClientError, BotoCoreError, KeyboardInterrupt)  # an S3 write that may not have happened
HEARTBEAT = "watchdog-heartbeat"
SINK = "event-sink-dlq"
MINUTE = timedelta(minutes=1)
STALL = timedelta(minutes=20)  # past the alarm's periods: the last invoked bucket does not breach, and missing data lags up to about 10
RECOVER = timedelta(minutes=15)  # for OK once the watchdog rule is enabled again
FOLLOW = timedelta(minutes=5)  # for the watchdog composite to follow its member's change
RECORDED = timedelta(minutes=5)  # for the INFRA_ALARM rows and the alarm history to catch up with the state
UNWRITTEN = timedelta(minutes=70)  # for an event to fail every try and land on the DLQ
ALARMED = timedelta(minutes=15)  # for the DLQ depth alarm (one 5 minute period) to change state
UPDATE, UPDATE_EVERY = timedelta(minutes=5), timedelta(seconds=5)  # for a function configuration update
MISSING = "-harness-missing"  # appended to EVENTS_TABLE: a table that does not exist
RECEIVE_WAIT = 10  # seconds: a long poll reads every SQS server, a short one can miss messages
REPLAY_VISIBILITY = 300  # seconds a received message stays hidden, as in terraform.md Unwritten Events


class CheckOpen(Exception):
    """Another check holds the lock."""


class RestoreFailed(Exception):
    """The prior state could not be put back, or the window could not be
    closed after it was; harness/open.json is kept."""


@contextmanager
def window(env: Env, check: str, record: Callable[[], Mapping[str, object]], *,
           pipelines: tuple[str, ...] | None = (), alarms: tuple[str, ...] = ()) -> Iterator[Mapping[str, object]]:
    """Takes the lock, writing OPEN_KEY only when no check holds it, then
    records the prior state with record() into OPEN_KEY and yields it. If
    record raises, nothing was changed and the lock is let go. On exit,
    however the body ends: restore, closed marker, delete OPEN_KEY. SIGTERM
    in the body acts as Ctrl-C; once a stopped check is put back, says so."""
    s3, (bucket, _) = env.client("s3"), discover(env.client("lambda"), env.names)
    opened = Window(check, env.now(), None, pipelines, alarms)
    try:
        s3.put_object(Bucket=bucket, Key=OPEN_KEY, IfNoneMatch="*", Body=json.dumps({**opened.to_json(), "prior": None}))
    except ClientError as e:
        if _code(e) in ("PreconditionFailed", "ConditionalRequestConflict"):
            raise CheckOpen(f"a check window is open ({OPEN_KEY}); wait for its check to end, or if none is "
                            f"running, {RESTORE_HINT}") from None
        raise
    try:
        prior = dict(record())
        s3.put_object(Bucket=bucket, Key=OPEN_KEY, Body=json.dumps({**opened.to_json(), "prior": prior}))
    except BaseException:
        try:
            s3.delete_object(Bucket=bucket, Key=OPEN_KEY)
        except CUT_OFF as e:
            raise RestoreFailed(f"{check} changed nothing, but its lock is still held ({_what(e)}); "
                                f"{RESTORE_HINT}") from None
        raise
    previous, stopped = signal.signal(signal.SIGTERM, signal.default_int_handler), False
    try:
        yield prior
    except KeyboardInterrupt:
        stopped = True
        raise
    finally:
        try:
            _close(env, s3, bucket, opened, prior)
        finally:
            signal.signal(signal.SIGTERM, previous)
        if stopped:
            print(f"stopped; {check} is put back and its window closed", file=sys.stderr)


def restore_open(env: Env) -> Result:
    """make check-restore: puts back the prior state OPEN_KEY holds and closes
    the window as its check would have."""
    s3, (bucket, _) = env.client("s3"), discover(env.client("lambda"), env.names)
    did, expected = (f"GetObject {OPEN_KEY} in {bucket}",), f"the state recorded in {OPEN_KEY} put back"
    try:
        data = json.loads(s3.get_object(Bucket=bucket, Key=OPEN_KEY)["Body"].read())
        opened, prior = Window.from_json(data), data["prior"]
        prior = None if prior is None else dict(prior)
    except ClientError as e:
        if _code(e) != "NoSuchKey":
            raise
        return Result("restore", did, expected, "no open check window, nothing to restore", True)
    except (KeyError, TypeError, ValueError):
        raise ValueError(f"{OPEN_KEY} is not a window marker") from None
    if prior is None:
        s3.delete_object(Bucket=bucket, Key=OPEN_KEY)
        return Result("restore", (*did, f"deleted {OPEN_KEY}"), expected,
                      f"{opened.check} stopped holding the lock before any change; nothing to restore", True)
    if opened.check not in RESTORERS:
        raise ValueError(f"{OPEN_KEY} names check {opened.check!r}, which has no restore")
    _close(env, s3, bucket, opened, prior)
    return Result("restore", (*did, f"put back what {opened.check} changed", f"closed its window, deleted {OPEN_KEY}"),
                  expected, f"the {opened.check} window open since {opened.start:%Y-%m-%dT%H:%M:%SZ} is closed", True)


def wait_for[T](probe: Callable[[], T | None], timeout: timedelta, every: timedelta, env: Env) -> T | None:
    """The first answer of probe that is not None, asked every `every`; None
    once timeout has passed."""
    deadline = env.now() + timeout
    while (found := probe()) is None and env.now() < deadline:
        env.sleep(every.total_seconds())
    return found


def throttled_alerts(env: Env) -> Result:
    """alerting.md, Delivery retries: an alert the dispatcher did not start
    for comes back on the alert queue after its 180 second visibility
    timeout. With the dispatcher at reserved concurrency 0, an alert that
    arrives stays on the queue, and once the concurrency is put back the queue
    drains with the alert DLQ depth unchanged. Only queue depths are read,
    never a message."""
    n, lam, sqs = env.names, env.client("lambda"), env.client("sqs")
    queue, dlq = (sqs.get_queue_url(QueueName=q)["QueueUrl"] for q in (n.alert_queue, n.alert_dlq))
    dlq_before, hold = sum(_depth(sqs, dlq)), []

    def record() -> dict[str, object]:
        reserved = lam.get_function_concurrency(FunctionName=n.alert_dispatcher).get("ReservedConcurrentExecutions")
        if reserved == 0:
            raise ValueError("the alert dispatcher is already throttled; set its reserved concurrency back first")
        if queued := sum(_depth(sqs, queue)):
            raise ValueError(f"{n.alert_queue} holds {queued} alert{'s' * (queued > 1)} already; "
                             "run the check on a quiet queue")
        return {"reserved": reserved}

    def held() -> int:
        hold.append(_depth(sqs, queue))
        return sum(hold[-1])

    with window(env, THROTTLE, record, alarms=(n.dlq_alarm("alert"),)) as recorded:
        lam.put_function_concurrency(FunctionName=n.alert_dispatcher, ReservedConcurrentExecutions=0)
        arrived = wait_for(lambda: held() or None, WAIT, EVERY, env) is not None
        if arrived:
            for _ in range(int(RETURN / EVERY)):
                env.sleep(EVERY.total_seconds())
                held()
            dlq_held = sum(_depth(sqs, dlq))
    prior = recorded["reserved"]
    did = [(f"recorded the reserved concurrency of {n.alert_dispatcher} ({'none' if prior is None else prior}) "
            f"in {OPEN_KEY}, then set it to 0"),
           (f"GetQueueAttributes of {n.alert_queue} every {EVERY.seconds} seconds, up to {WAIT} for an alert, "
            f"then {RETURN} more"), "put the reserved concurrency back"]
    expected = (f"an alert queued within {WAIT} still on {n.alert_queue} after {RETURN} more, then "
                f"{n.alert_queue} empty on two reads in a row within {DRAIN} of the restore, "
                f"{n.alert_dlq} depth unchanged")
    if not arrived:
        return Result(THROTTLE, tuple(did), expected, "no alert arrived in the window; the reserved concurrency is "
                      "put back", True, False)
    how = ("the queue mapping took an alert while the dispatcher was at 0" if any(h for _, h in hold)
           else "the alerts waited visible while the dispatcher was at 0")
    if not sum(map(sum, hold[-2:])) and dlq_held == dlq_before:  # two reads: one can lag
        return Result(THROTTLE, tuple(did), expected, f"{how}; the alert left the queue while the dispatcher was "
                      f"at 0; {n.alert_dlq} depth {dlq_before}", False)
    reads: list[int] = []

    def empty_twice() -> bool | None:
        reads.append(sum(_depth(sqs, queue)))
        return reads[-2:] == [0, 0] or None

    drained = wait_for(empty_twice, DRAIN, DRAIN_EVERY, env)
    dlq_after = sum(_depth(sqs, dlq))
    did += [f"GetQueueAttributes of {n.alert_queue} every {DRAIN_EVERY.seconds // 60} minute until empty twice",
            f"GetQueueAttributes of {n.alert_dlq} before and after"]
    saw = (f"{how}; {n.alert_dlq} depth {dlq_before} before, {dlq_after} after; {n.alert_queue} "
           + ("empty after the restore" if drained else f"not empty on two reads in a row within {DRAIN} (last read {reads[-1]})"))
    return Result(THROTTLE, tuple(did), expected, saw, bool(drained) and dlq_after == dlq_before)


def _depth(sqs, queue: str) -> tuple[int, int]:
    """(visible, not visible) messages: counts only, never a message."""
    attributes = sqs.get_queue_attributes(QueueUrl=queue, AttributeNames=list(QUEUED))["Attributes"]
    return int(attributes[QUEUED[0]]), int(attributes[QUEUED[1]])


def _restore_concurrency(env: Env, prior: Mapping[str, object]) -> None:
    """The recorded count, or a delete when there was none."""
    lam, fn, reserved = env.client("lambda"), env.names.alert_dispatcher, prior["reserved"]
    if reserved is None:
        lam.delete_function_concurrency(FunctionName=fn)
    elif isinstance(reserved, int) and not isinstance(reserved, bool) and reserved >= 0:
        lam.put_function_concurrency(FunctionName=fn, ReservedConcurrentExecutions=reserved)
    else:
        raise ValueError("the recorded reserved concurrency is not a count")


def watchdog_heartbeat(env: Env) -> Result:
    """terraform.md, CloudWatch Alarms (the heartbeat): with the watchdog's schedule rule
    disabled the heartbeat alarm goes to ALARM within its periods plus about
    10 minutes, and back to OK once the watchdog runs again, the watchdog
    composite following each change; alerting.md, CloudWatch Alarms: each
    change is one INFRA_ALARM row at its second."""
    n, rules, cw = env.names, env.client("events"), env.client("cloudwatch")
    rule, alarm, composite = n.watchdog_rule, n.heartbeat_alarm, n.component_alarm("watchdog")
    found = _alarm(cw, alarm)
    timeout = found["EvaluationPeriods"] * timedelta(seconds=found["Period"]) + STALL

    def record() -> dict[str, object]:
        if (state := rules.describe_rule(Name=rule)["State"]) != "ENABLED":
            raise ValueError(f"the {rule} rule is {state}, not ENABLED; enable it first")
        if found["StateValue"] != "OK":
            raise ValueError(f"{alarm} is {found['StateValue']}, not OK; run the check once it is OK")
        if (state := _composite(cw, composite)["StateValue"]) != "OK":
            raise ValueError(f"{composite} is {state}, not OK; run the check once it is OK")
        return {"state": "ENABLED"}

    with window(env, HEARTBEAT, record, pipelines=None, alarms=(alarm, composite)):
        start = env.now()
        rules.disable_rule(Name=rule)
        alarmed = wait_for(lambda: _in_state(cw, alarm, "ALARM"), timeout, MINUTE, env)
        took = env.now() - start
        followed = alarmed and wait_for(lambda: _composite_in_state(cw, composite, "ALARM"), FOLLOW, MINUTE, env)
    did = (f"recorded the state of {rule} (ENABLED) in {OPEN_KEY}, then disabled it",
           f"DescribeAlarms {alarm} every minute, up to {timeout} for ALARM, then {composite} up to {FOLLOW}",
           f"enabled {rule}", f"DescribeAlarms {alarm} every minute, up to {RECOVER} for OK, then {composite} up to {FOLLOW}",
           f"DescribeAlarmHistory of {alarm} and Query {n.events_table} for its INFRA_ALARM rows")
    expected = (f"{alarm} in ALARM within {timeout} and back to OK within {RECOVER} of the enable, {composite} "
                f"following each change within {FOLLOW}, with one INFRA_ALARM row for each change of {alarm} "
                "within a second of its alarm history time")
    if not alarmed:
        return Result(HEARTBEAT, did[:3], expected, f"no ALARM within {timeout}; {rule} is enabled again", False)
    if not followed:
        return Result(HEARTBEAT, did[:3], expected, f"{alarm} went to ALARM {took} after the disable, but "
                      f"{composite} not in ALARM within {FOLLOW} of it; {rule} is enabled again", False)
    enabled, slack = env.now(), f"look in Slack for the {composite} INFRA_ALARM message, whose reason names {alarm}"
    if not wait_for(lambda: _in_state(cw, alarm, "OK"), RECOVER, MINUTE, env):
        return Result(HEARTBEAT, did[:4], expected, f"{alarm} went to ALARM {took} after the disable, but no OK "
                      f"within {RECOVER} of the enable: a rate() rule can stall after it is enabled; disable and "
                      f"enable {rule} again; {slack}", False)
    back = f"{alarm} went to ALARM {took} after the disable and back to OK {env.now() - enabled} after the enable"
    if not wait_for(lambda: _composite_in_state(cw, composite, "OK"), FOLLOW, MINUTE, env):
        return Result(HEARTBEAT, did[:4], expected, f"{back}, but {composite} not OK within {FOLLOW} of it; {slack}",
                      False)
    went = f"{back}, and {composite} with it"
    problems: list[str] = []

    def rows_match() -> bool | None:
        problems[:] = _heartbeat_rows(env, alarm, start)
        return not problems or None

    if wait_for(rows_match, RECORDED, MINUTE, env):
        return Result(HEARTBEAT, did, expected, f"{went}, one INFRA_ALARM row for each change; {slack}", True)
    return Result(HEARTBEAT, did, expected, f"{went}; {'; '.join(problems)}; {slack}", False)


def _heartbeat_rows(env: Env, alarm: str, start: datetime) -> list[str]:
    """What is wrong with the alarm's changes since start: none when the
    history and the events table each hold one ALARM and one OK, every change
    with exactly one row within a second of it."""
    now, table = env.now(), env.resource("dynamodb").Table(env.names.events_table)
    history = [h for page in env.client("cloudwatch").get_paginator("describe_alarm_history").paginate(
        AlarmName=alarm, HistoryItemType="StateUpdate", StartDate=start, EndDate=now) for h in page["AlarmHistoryItems"]]
    rows = [e for e in read_events(table, ("INFRASTRUCTURE",), start - ALARM_TIME_TOLERANCE, now)
            if e.type == "INFRA_ALARM" and e.message.partition(": ")[0] == alarm]
    problems = []
    for what, states in (("alarm history", [json.loads(h["HistoryData"])["newState"]["stateValue"] for h in history]),
                         ("INFRA_ALARM rows", [e.message.partition(": ")[2].split(" ", 1)[0] for e in rows])):
        if sorted(states) != ["ALARM", "OK"]:
            problems.append(f"{what} {', '.join(sorted(states)) or 'none'}, not one ALARM and one OK")
    unrecorded, twice = match_transitions(history, rows)
    return problems + [f"{label}: {', '.join(items)}" for label, items in
                       (("not recorded", unrecorded), ("recorded more than once", twice)) if items]


def _restore_rule(env: Env, prior: Mapping[str, object]) -> None:
    """record() only ever writes ENABLED."""
    if prior["state"] != "ENABLED":
        raise ValueError("the recorded rule state is not ENABLED")
    env.client("events").enable_rule(Name=env.names.watchdog_rule)


def event_sink_dlq(env: Env) -> Result:
    """terraform.md, Unwritten Events: an event the event-sink fails to write
    on every try lands on its DLQ, whose depth alarm fires, and invoking the
    event-sink with the message's requestPayload writes it. The event-sink's
    EVENTS_TABLE names a missing table while the check holds. Messages and
    payloads are counted, never shown."""
    n, lam, sqs, cw = env.names, env.client("lambda"), env.client("sqs"), env.client("cloudwatch")
    fn, alarm, dlq = n.event_sink, n.dlq_alarm("event_sink"), sqs.get_queue_url(QueueName=n.event_sink_dlq)["QueueUrl"]

    def record() -> dict[str, object]:
        if queued := sum(_depth(sqs, dlq)):
            raise ValueError(f"{n.event_sink_dlq} holds {queued} message{'s' * (queued > 1)} already; "
                             "replay or remove what is there first")
        config = lam.get_function_configuration(FunctionName=fn)
        if (status := config.get("LastUpdateStatus")) != "Successful":
            raise ValueError(f"{fn} has LastUpdateStatus {status}, not Successful; run the check once its update is done")
        table = config.get("Environment", {}).get("Variables", {}).get("EVENTS_TABLE", "")
        if not table or not _table_exists(env.client("dynamodb"), table):
            raise ValueError(f"the EVENTS_TABLE of {fn} names no existing table")
        return {"events_table": table}

    with window(env, SINK, record, pipelines=None, alarms=(alarm, n.errors_alarm("event_sink"))) as recorded:
        start = env.now()
        _put_events_table(env, f"{recorded['events_table']}{MISSING}")
        arrived = wait_for(lambda: sum(_depth(sqs, dlq)) or None, UNWRITTEN, MINUTE, env)
        took = env.now() - start
        alarmed = arrived is not None and wait_for(lambda: _in_state(cw, alarm, "ALARM"), ALARMED, MINUTE, env)
    did = [(f"recorded the EVENTS_TABLE of {fn} in {OPEN_KEY}, then set it to a table that does not exist, "
            "keeping the other variables"),
           (f"GetQueueAttributes of {n.event_sink_dlq} every minute, up to {UNWRITTEN} for a message, then "
            f"DescribeAlarms {alarm} up to {ALARMED} for ALARM"), "put EVENTS_TABLE back"]
    expected = (f"a message on {n.event_sink_dlq} within {UNWRITTEN} and {alarm} in ALARM within {ALARMED}; after "
                f"the restore, every message replayed with no FunctionError and deleted, {n.event_sink_dlq} empty "
                f"on two reads a minute apart and {alarm} back to OK within {ALARMED}")
    if arrived is None:
        return Result(SINK, tuple(did), expected, "no event arrived in the window; EVENTS_TABLE is put back", True, False)
    replayed, failed, other = _replay(env, dlq)
    did += [(f"received every message on {n.event_sink_dlq}, invoked {fn} with the requestPayload of each it "
             "failed every try on and deleted those whose invoke returned no FunctionError"),
            (f"GetQueueAttributes of {n.event_sink_dlq} every minute until empty twice, then DescribeAlarms "
             f"{alarm} up to {ALARMED} for OK")]
    saw = [f"{arrived} message{'s' * (arrived > 1)} on {n.event_sink_dlq} {took} after the change",
           f"{alarm} went to ALARM" if alarmed else f"{alarm} not in ALARM within {ALARMED}",
           f"replayed and deleted {replayed}"
           + (f", {failed} failed (FunctionError or an invoke error) and left" if failed else "")
           + (f", {other} from another function or condition left" if other else "")]
    reads: list[int] = []

    def empty_twice() -> bool | None:
        reads.append(sum(_depth(sqs, dlq)))
        return reads[-2:] == [0, 0] or None

    drained = cleared = False
    if replayed and not failed + other:
        drained = bool(wait_for(empty_twice, DRAIN, MINUTE, env))
        saw.append(f"{n.event_sink_dlq} empty on two reads a minute apart" if drained else
                   f"{n.event_sink_dlq} not empty on two reads in a row within {DRAIN} (last read {reads[-1]})")
    if drained:
        cleared = bool(wait_for(lambda: _in_state(cw, alarm, "OK"), ALARMED, MINUTE, env))
        saw.append(f"{alarm} back to OK" if cleared else f"{alarm} not OK within {ALARMED}")
    return Result(SINK, tuple(did), expected, "; ".join(saw), bool(alarmed) and cleared)


def _replay(env: Env, dlq: str) -> tuple[int, int, int]:
    """(replayed, failed, other): receives every message on the DLQ. One the
    event-sink failed every try on is invoked again, synchronously, with its
    requestPayload and deleted only when the invoke returns no FunctionError.
    The rest stay, visible again after REPLAY_VISIBILITY."""
    sqs, lam, fn = env.client("sqs"), env.client("lambda"), env.names.event_sink
    seen: set[str] = set()
    replayed = failed = other = 0
    while fresh := [m for m in sqs.receive_message(
            QueueUrl=dlq, MaxNumberOfMessages=10, VisibilityTimeout=REPLAY_VISIBILITY,
            WaitTimeSeconds=RECEIVE_WAIT).get("Messages", []) if m["MessageId"] not in seen]:
        for m in fresh:
            seen.add(m["MessageId"])
            if (payload := _failed_payload(m["Body"], fn)) is None:
                other += 1
                continue
            try:
                clean = "FunctionError" not in lam.invoke(FunctionName=fn, InvocationType="RequestResponse",
                                                          Payload=payload)
            except (ClientError, BotoCoreError):  # throttled by its reserved concurrency, say: left to retry
                clean = False
            if clean:
                sqs.delete_message(QueueUrl=dlq, ReceiptHandle=m["ReceiptHandle"])
                replayed += 1
            else:
                failed += 1
    return replayed, failed, other


def _failed_payload(body: str, fn: str) -> bytes | None:
    """The requestPayload of Lambda's record of an invoke of fn that failed
    every try; None for any other message."""
    try:
        record = json.loads(body)
        context, payload = record["requestContext"], record["requestPayload"]
        arn, condition = context["functionArn"], context["condition"]
    except (ValueError, TypeError, KeyError):
        return None
    if condition != "RetriesExhausted" or not isinstance(arn, str) or arn.split(":")[6:7] != [fn]:
        return None
    return json.dumps(payload).encode()


def _put_events_table(env: Env, table: str) -> None:
    """Sets the event-sink's EVENTS_TABLE with its other variables as they are
    and waits for the update. The variables stay in memory, never shown."""
    lam, fn = env.client("lambda"), env.names.event_sink
    _update_status(env, lam, fn)  # Lambda refuses an update while one is in progress
    config = lam.get_function_configuration(FunctionName=fn)
    if (variables := _variables(config)) is None:  # an update would replace the map with this one variable
        raise ValueError(f"the variables of {fn} could not be read; nothing is changed")
    lam.update_function_configuration(FunctionName=fn, RevisionId=config["RevisionId"],
                                      Environment={"Variables": {**variables, "EVENTS_TABLE": table}})
    if (status := _update_status(env, lam, fn)) != "Successful":
        raise ValueError(f"the update of {fn} ended {status}")


def _update_status(env: Env, lam, fn: str) -> str:
    """LastUpdateStatus once no update is in progress; InProgress after UPDATE."""
    def done() -> str | None:
        status = lam.get_function_configuration(FunctionName=fn).get("LastUpdateStatus", "")
        return None if status == "InProgress" else status
    return wait_for(done, UPDATE, UPDATE_EVERY, env) or "InProgress"


def _variables(config: Mapping[str, Any]) -> Mapping[str, str] | None:
    """The function's variables, or None when they could not be read (no EVENTS_TABLE among them)."""
    variables = config.get("Environment", {}).get("Variables", {})
    return variables if "EVENTS_TABLE" in variables else None


def _restore_events_table(env: Env, prior: Mapping[str, object]) -> None:
    """Puts the recorded table back only over the check's own missing name;
    nothing to do when it is already back."""
    table = prior["events_table"]
    if not isinstance(table, str) or not table or table.endswith(MISSING):
        raise ValueError("the recorded EVENTS_TABLE is not a table name")
    fn = env.names.event_sink
    live = (_variables(env.client("lambda").get_function_configuration(FunctionName=fn)) or {}).get("EVENTS_TABLE")
    if live == table:
        return
    if live != f"{table}{MISSING}":
        raise ValueError(f"the EVENTS_TABLE of {fn} is neither the recorded table nor the check's missing name")
    _put_events_table(env, table)


def _table_exists(dynamodb, table: str) -> bool:
    try:
        dynamodb.describe_table(TableName=table)
    except ClientError as e:
        if _code(e) == "ResourceNotFoundException":
            return False
        raise
    return True


def _alarm(cw, name: str) -> Mapping[str, Any]:
    if not (found := cw.describe_alarms(AlarmNames=[name])["MetricAlarms"]):
        raise ValueError(f"no alarm {name}")
    return found[0]


def _in_state(cw, name: str, state: str) -> bool | None:
    return _alarm(cw, name)["StateValue"] == state or None


def _composite(cw, name: str) -> Mapping[str, Any]:
    """DescribeAlarms returns composite alarms only when AlarmTypes asks for them."""
    if not (found := cw.describe_alarms(AlarmNames=[name], AlarmTypes=["CompositeAlarm"])["CompositeAlarms"]):
        raise ValueError(f"no composite alarm {name}: deploy an Interlock with component composite alarms first")
    return found[0]


def _composite_in_state(cw, name: str, state: str) -> bool | None:
    return _composite(cw, name)["StateValue"] == state or None


RESTORERS: dict[str, Restore] = {THROTTLE: _restore_concurrency, HEARTBEAT: _restore_rule,
                                 SINK: _restore_events_table}


def _close(env: Env, s3, bucket: str, opened: Window, prior: Mapping[str, object]) -> None:
    """Ctrl-C and SIGTERM are ignored during the restore. A failed restore,
    or a failed or stopped close after it, keeps OPEN_KEY. The closed marker
    goes before the delete: verify reads OPEN_KEY first, so the window is
    never missing."""
    handlers = {s: signal.signal(s, signal.SIG_IGN) for s in (signal.SIGINT, signal.SIGTERM)}
    try:
        RESTORERS[opened.check](env, prior)
    except BaseException as e:  # noqa: BLE001
        raise RestoreFailed(f"restoring {opened.check} failed ({_what(e)}); {OPEN_KEY} is kept, "
                            f"{RESTORE_HINT}") from None
    finally:
        for s, handler in handlers.items():
            signal.signal(s, handler)
    key = f"{CLOSED_PREFIX}{int(opened.start.timestamp() * 1000)}-{opened.check}.json"
    try:
        s3.put_object(Bucket=bucket, Key=key, Body=json.dumps(replace(opened, end=env.now()).to_json()))
        s3.delete_object(Bucket=bucket, Key=OPEN_KEY)
    except CUT_OFF as e:
        raise RestoreFailed(f"{opened.check} is put back, but its window is still open; {RESTORE_HINT} "
                            f"({_what(e)})") from None


def _code(e: ClientError) -> str:
    return e.response.get("Error", {}).get("Code", "unknown")


def _what(e: BaseException) -> str:
    """The call and error code only: a message can echo request values."""
    return f"{e.operation_name} {_code(e)}" if isinstance(e, ClientError) else type(e).__name__
