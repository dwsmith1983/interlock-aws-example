"""make check-<name>: live checks against the deployed stack. Each returns a
Result, printed as what it did, what it expected and what it saw. READ_ONLY
checks make read calls only; a CHANGING check runs only with CONFIRM=1."""
import argparse
import os
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from harness import changing, readonly
from harness.env import Env, Result, show
from harness.events import SINCE_FORM, parse_since
from harness.stack import names

Check = Callable[[Env], Result]
READ_ONLY: dict[str, Check] = {
    "rule-dimensions": readonly.rule_dimensions,
    "config-index": readonly.config_index,
    "watchdog-policy": readonly.watchdog_policy,
    "alarm-history": readonly.alarm_history,
    "read-capacity": readonly.read_capacity,
    "sns-topics": readonly.sns_topics,
}
CHANGING: dict[str, Check] = {"throttled-alerts": changing.throttled_alerts,
                              "watchdog-heartbeat": changing.watchdog_heartbeat,
                              "event-sink-dlq": changing.event_sink_dlq, "restore": changing.restore_open}


def run(name: str, env: Env, confirm: bool) -> Result:
    if name in CHANGING:
        if not confirm:
            raise PermissionError(f"{name} changes the stack; run it with CONFIRM=1")
        return CHANGING[name](env)
    return READ_ONLY[name](env)


def make_env(environment: str) -> Env:
    """Raises ValueError on a missing AWS_REGION or a bad environment before
    any session is made."""
    if not (region := os.environ.get("AWS_REGION")):
        raise ValueError("AWS_REGION must be set")
    n = names(environment)
    session = boto3.Session(region_name=region)
    return Env(n, region, session.client, session.resource, lambda: datetime.now(UTC), time.sleep)


def main(argv: Sequence[str] | None = None) -> int:
    """1 at the first check that failed, or when a restore failed; else 2 when
    a check was not judged, or on a refused or unknown check, an open check
    window, a usage error or an AWS error; else 0.
    A check not judged does not stop the ones after it."""
    parser = argparse.ArgumentParser(description="Runs live checks against the deployed stack.")
    parser.add_argument("checks", nargs="+", metavar="check", help="run in order, stopping at the first that fails")
    parser.add_argument("--environment", required=True)
    parser.add_argument("--confirm", action="store_true", default=os.environ.get("CONFIRM") == "1",
                        help="allow a check that changes the stack; CONFIRM=1 sets it")
    parser.add_argument("--since", default="", help=f"{SINCE_FORM}; the earliest event when empty")
    args = parser.parse_args(argv)
    known = READ_ONLY | CHANGING
    if unknown := [c for c in args.checks if c not in known]:
        print(f"unknown check {unknown[0]!r}; known checks: {', '.join(known)}", file=sys.stderr)
        return 2
    if refused := [c for c in args.checks if c in CHANGING and not args.confirm]:
        print(f"{refused[0]} changes the stack; run it with CONFIRM=1", file=sys.stderr)
        return 2
    try:
        env, code = make_env(args.environment), 0
        if args.since:
            env = replace(env, since=parse_since(args.since, env.now()))
        for name in args.checks:
            show(r := run(name, env, args.confirm), sys.stdout)
            if not r.ok:
                return 1
            if not r.judged:
                code = 2
        return code
    except ClientError as e:  # the code only: an error message can echo request values
        print(f"AWS error: {e.operation_name} {e.response.get('Error', {}).get('Code', 'unknown')}", file=sys.stderr)
    except BotoCoreError as e:
        print(f"AWS error: {type(e).__name__}", file=sys.stderr)
    except KeyboardInterrupt:  # a window that closed has said so
        print("stopped; if a check window is still open, run make check-restore CONFIRM=1", file=sys.stderr)
        return 130
    except changing.RestoreFailed as e:
        print(e, file=sys.stderr)
        return 1
    except (ValueError, changing.CheckOpen) as e:
        print(e, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
