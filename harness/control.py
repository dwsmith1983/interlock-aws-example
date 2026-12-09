"""Control table reads: Query only, never Scan."""
from dataclasses import dataclass
from datetime import datetime

from boto3.dynamodb.conditions import Key

from harness.events import pages

LIVE_INDEX = "live"  # sparse: CONFIG and PROBLEM rows


@dataclass(frozen=True)
class Problem:
    pipeline: str
    run_key: str
    type: str
    first_seen: datetime
    count: int
    stopped: bool  # the row has stoppedAt: a STOP_REMINDERS row stopped its reminders


def open_problems(control) -> list[Problem]:
    """The live index is eventually consistent: a problem opened or cleared
    in the last few seconds can be missing or still listed."""
    out = []
    for item in pages(control, IndexName=LIVE_INDEX, KeyConditionExpression=Key("live").eq("PROBLEM")):
        _, run_key, kind = item["SK"].split("#", 2)
        out.append(Problem(item["PK"].removeprefix("PIPELINE#"), run_key, kind,
                           datetime.fromisoformat(item["firstSeen"]), int(item["count"]), bool(item.get("stoppedAt"))))
    return out


def live_configs(control) -> list[str]:
    """The pipeline IDs of the CONFIG rows on the live index, where Interlock's
    config cache reads them. The index is eventually consistent too."""
    return sorted(item["PK"].removeprefix("PIPELINE#")
                  for item in pages(control, IndexName=LIVE_INDEX, KeyConditionExpression=Key("live").eq("CONFIG"))
                  if item["SK"] == "CONFIG")
