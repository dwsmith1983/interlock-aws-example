"""Renders the pipeline files and the mapping file the interlock module reads.

Each template becomes one pipeline per feed, <template>-<feed>, which makes
this the only source of pipeline IDs. The files are written as JSON, which is
YAML, with sorted keys, so the same input always gives the same bytes.

    python -m pipelines.render --environment dev --out build/rendered
"""
import argparse
import json
import re
import sys
from datetime import timedelta
from pathlib import Path

from pipelines.timing import FEEDS, MAX_LANDING_LAG, TIMINGS, Timing

# The Terraform environment: it prefixes the rollup function names.
ENVIRONMENT_RE = re.compile(r"[a-z][a-z0-9-]*")
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


def _rule(key: str, check: str, field: str | None = None, value: object = None) -> dict[str, object]:
    rule: dict[str, object] = {"key": key, "check": check}
    if field is not None:
        rule.update(field=field, value=value)
    return rule


TEMPLATES = {
    "silver-cdr-hour": {
        "description": "Hourly CDR rollup", "function": "cdr-rollup-hour", "criticality": "high",
        "trigger": _rule("hourly-status", "equals", "complete", True), "rules": [],
    },
    "silver-cdr-day": {
        "description": "Daily CDR rollup with the partner file", "function": "cdr-rollup-day", "criticality": "high",
        "trigger": _rule("daily-status", "equals", "all_hours_complete", True),
        "rules": [_rule("partner-file", "exists")],
    },
    "banking-close": {
        "description": "Close of business rollup", "function": "banking-rollup", "criticality": "critical",
        "trigger": _rule("cob_status", "equals", "complete", True),
        # lag_seconds is how late the file landed in S3 against its plan, not
        # the consumer's own delay, so an SQS retry does not add to it.
        "rules": [_rule("consumer_lag", "lte", "lag_seconds", MAX_LANDING_LAG // timedelta(seconds=1))],
    },
}

# Reminder per level for open problems: long enough that never dates do not
# flood the channel before their reminders are stopped.
LEVELS = {"critical": {"reminder": "30m"}, "high": {"reminder": "2h"}}


def go_duration(d: timedelta) -> str:
    minutes = int(d.total_seconds()) // 60
    return f"{minutes // 60}h" if minutes % 60 == 0 else f"{minutes}m"


def clock(offset: timedelta, hourly: bool) -> tuple[str, int]:
    """Config time and day offset; an hourly ":MM" falls in [1h, 2h) after H:00."""
    if hourly:
        if not HOUR <= offset < 2 * HOUR:
            raise ValueError(f"hourly offset {offset} is not in the hour after the run hour")
        return f":{(offset - HOUR) // timedelta(minutes=1):02d}", 0
    days, rest = divmod(offset, DAY)
    minutes = rest // timedelta(minutes=1)
    return f"{minutes // 60:02d}:{minutes % 60:02d}", days


def pipeline(template: str, feed: str, environment: str) -> dict:
    spec, t, zone = TEMPLATES[template], TIMINGS[template], FEEDS[feed]
    return {
        "pipeline": {
            "id": f"{template}-{feed}",
            "owner": "data-platform",
            "description": f"{spec['description']} for the {feed} feed ({zone})",
        },
        "schedule": {
            "timezone": zone,
            "trigger": _with_offset(spec["trigger"], "cutoff", t.cutoff, t),
            **({"evaluation": {"window": go_duration(t.evaluation_window), "interval": "5m"}}
               if t.evaluation_window else {}),
        },
        "sla": _with_offset(
            {"expectedDuration": go_duration(t.expected_duration), "timezone": zone}, "deadline", t.breach, t
        ),
        "validation": {"trigger": "ALL", "rules": [spec["trigger"], *spec["rules"]]},
        "job": {"type": "lambda", "config": {"functionName": f"{environment}-{spec['function']}"}},
        "postRun": {"watchWindow": go_duration(t.watch_window)},
    }


def _with_offset(block: dict, field: str, offset: timedelta, t: Timing) -> dict:
    value, days = clock(offset, t.hourly)
    out = {**block, field: value}
    if days:
        out[f"{field}DayOffset"] = days
    return out


def _write(path: Path, doc: dict) -> None:
    path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n")


def render(out: Path, environment: str) -> list[Path]:
    """Writes out/pipelines/<id>.yaml for each template and feed, out/mapping.yaml
    and out/environment, which the root module checks against var.environment."""
    if not ENVIRONMENT_RE.fullmatch(environment):
        raise ValueError(f"environment {environment!r} must be lowercase letters, digits and -, starting with a letter")
    (out / "pipelines").mkdir(parents=True, exist_ok=True)
    (out / "environment").write_text(environment + "\n")
    written, levels = [], {}
    for template in TEMPLATES:
        for feed in FEEDS:
            cfg = pipeline(template, feed, environment)
            pipeline_id = cfg["pipeline"]["id"]
            path = out / "pipelines" / f"{pipeline_id}.yaml"
            _write(path, cfg)
            written.append(path)
            levels[pipeline_id] = {"criticality": TEMPLATES[template]["criticality"]}
    _write(out / "mapping.yaml", {"pipelines": levels, "levels": LEVELS})
    return [*written, out / "mapping.yaml", out / "environment"]


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument("--environment", required=True)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    written = render(args.out, args.environment)
    print(f"rendered {len(written)} files into {args.out}", file=sys.stderr)


if __name__ == "__main__":
    main()
