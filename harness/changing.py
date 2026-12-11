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
from datetime import timedelta

from botocore.exceptions import BotoCoreError, ClientError

from harness.env import Env, Result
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


RESTORERS: dict[str, Restore] = {THROTTLE: _restore_concurrency}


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
