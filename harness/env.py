"""What a live check is given and what it returns, and how a result prints."""
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TextIO

from harness.stack import Names


@dataclass(frozen=True)
class Result:
    name: str
    did: tuple[str, ...]
    expected: str
    saw: str
    ok: bool
    judged: bool = True  # False when the stack had nothing to judge yet; exit 2 unless a check failed


@dataclass(frozen=True)
class Env:
    names: Names
    region: str
    client: Callable[[str], object]  # boto3 client by service name
    resource: Callable[[str], object]  # boto3 resource by service name
    now: Callable[[], datetime]
    sleep: Callable[[float], None]
    since: datetime | None = None  # SINCE as given; None for the earliest event


def show(r: Result, out: TextIO) -> None:
    print(f"check {r.name}", file=out)
    for line in r.did:
        print(f"did: {line}", file=out)
    print(f"expected: {r.expected}", file=out)
    print(f"saw: {r.saw}", file=out)
    print(f"{'FAILED' if not r.ok else 'NOT JUDGED' if not r.judged else 'OK'} {r.name}", file=out)
