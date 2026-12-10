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

from botocore.exceptions import BotoCoreError, ClientError

from harness.env import Env, Result
from harness.stack import discover
from harness.windows import CLOSED_PREFIX, OPEN_KEY, Window

Restore = Callable[[Env, Mapping[str, object]], None]
RESTORE_HINT = "run make check-restore CONFIRM=1"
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


RESTORERS: dict[str, Restore] = {}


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
