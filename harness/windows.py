"""Check window markers in the data bucket. A changing check writes OPEN_KEY
when it starts (the lock, with the state it changed) and a marker under
CLOSED_PREFIX once it has restored."""
from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from botocore.exceptions import ClientError

OPEN_KEY = "harness/open.json"
CLOSED_PREFIX = "harness/windows/"
WINDOW_MARGIN = timedelta(minutes=15)  # a check's effects can show this long after it ends


@dataclass(frozen=True)
class Window:
    check: str
    start: datetime
    end: datetime | None  # None while open
    pipelines: tuple[str, ...] | None  # None means every pipeline
    alarms: tuple[str, ...]  # alarms the check may raise

    def to_json(self) -> dict[str, Any]:
        return {"check": self.check, "start": self.start.astimezone(UTC).isoformat(),
                "end": None if self.end is None else self.end.astimezone(UTC).isoformat(),
                "pipelines": None if self.pipelines is None else list(self.pipelines), "alarms": list(self.alarms)}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Window:
        """Other keys, such as the prior state in OPEN_KEY, are ignored."""
        end, pipelines = data["end"], data["pipelines"]
        return cls(data["check"], _time(data["start"]), None if end is None else _time(end),
                   None if pipelines is None else tuple(pipelines), tuple(data["alarms"]))


def holds_alarm(windows: Sequence[Window], alarm: str, at: datetime) -> bool:
    """Whether a window naming the alarm covers the time, up to WINDOW_MARGIN
    after it closed; an open window covers every time from its start."""
    return any(alarm in w.alarms and w.start <= at <= (w.end or at) + WINDOW_MARGIN for w in windows)


def read_windows(s3, bucket: str) -> list[Window]:
    """The open window, if any, then every closed one; sorted by start time."""
    windows = []
    try:
        windows.append(_window(OPEN_KEY, s3.get_object(Bucket=bucket, Key=OPEN_KEY)["Body"].read()))
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") != "NoSuchKey":
            raise
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=CLOSED_PREFIX):
        for key in (o["Key"] for o in page.get("Contents", []) if o["Key"].endswith(".json")):
            windows.append(_window(key, s3.get_object(Bucket=bucket, Key=key)["Body"].read()))
    return sorted(windows, key=lambda w: w.start)


def _window(key: str, body: bytes) -> Window:
    try:
        return Window.from_json(json.loads(body))
    except (KeyError, TypeError, ValueError):
        raise ValueError(f"{key} is not a window marker") from None


def _time(value: str) -> datetime:
    t = datetime.fromisoformat(value)
    if t.tzinfo is None:
        raise ValueError("times must carry an offset")
    return t
