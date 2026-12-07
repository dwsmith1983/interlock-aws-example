"""Tests for the pipeline and mapping rendering."""
import json

import pytest

from pipelines.render import render

FEED_ZONES = {"tyo": "Asia/Tokyo", "sin": "Asia/Singapore", "lon": "Europe/London",
              "nyc": "America/New_York", "lax": "America/Los_Angeles"}
TEMPLATES = ["banking-close", "silver-cdr-day", "silver-cdr-hour"]
IDS = sorted(f"{t}-{f}" for t in TEMPLATES for f in FEED_ZONES)


@pytest.fixture
def out(tmp_path):
    render(tmp_path, "dev")
    return tmp_path


def load(path):
    return json.loads(path.read_text())


def config(out, pipeline_id):
    return load(out / "pipelines" / f"{pipeline_id}.yaml")


def test_renders_fifteen_pipeline_files(out):
    assert sorted(p.stem for p in (out / "pipelines").iterdir()) == IDS
    for pipeline_id in IDS:
        assert config(out, pipeline_id)["pipeline"]["id"] == pipeline_id


@pytest.mark.parametrize("feed", sorted(FEED_ZONES))
def test_each_feed_runs_in_its_zone(out, feed):
    for template in TEMPLATES:
        cfg = config(out, f"{template}-{feed}")
        assert cfg["schedule"]["timezone"] == FEED_ZONES[feed]
        assert cfg["sla"]["timezone"] == FEED_ZONES[feed]


HOUR_TRIGGER = {"key": "hourly-status", "check": "equals", "field": "complete", "value": True}
DAY_TRIGGER = {"key": "daily-status", "check": "equals", "field": "all_hours_complete", "value": True}
COB_TRIGGER = {"key": "cob_status", "check": "equals", "field": "complete", "value": True}

# One pipeline per template: its schedule, sla, validation rules, watch window and job.
EXPECTED = {
    "silver-cdr-hour-tyo": (
        {"timezone": "Asia/Tokyo", "trigger": {**HOUR_TRIGGER, "cutoff": ":50"}},
        {"deadline": ":30", "expectedDuration": "10m", "timezone": "Asia/Tokyo"},
        [HOUR_TRIGGER], "1h", "dev-cdr-rollup-hour",
    ),
    "silver-cdr-day-lon": (
        {"timezone": "Europe/London", "trigger": {**DAY_TRIGGER, "cutoff": "03:00", "cutoffDayOffset": 1},
         "evaluation": {"window": "195m", "interval": "5m"}},
        {"deadline": "02:00", "deadlineDayOffset": 1, "expectedDuration": "30m", "timezone": "Europe/London"},
        [DAY_TRIGGER, {"key": "partner-file", "check": "exists"}], "4h", "dev-cdr-rollup-day",
    ),
    "banking-close-nyc": (
        {"timezone": "America/New_York", "trigger": {**COB_TRIGGER, "cutoff": "19:00"}},
        {"deadline": "18:00", "expectedDuration": "15m", "timezone": "America/New_York"},
        [COB_TRIGGER, {"key": "consumer_lag", "check": "lte", "field": "lag_seconds", "value": 600}],
        "3h", "dev-banking-rollup",
    ),
}


@pytest.mark.parametrize("pipeline_id", sorted(EXPECTED))
def test_schedule_sla_validation_and_job(out, pipeline_id):
    schedule, sla, rules, window, function = EXPECTED[pipeline_id]
    cfg = config(out, pipeline_id)
    assert cfg["schedule"] == schedule
    assert cfg["sla"] == sla  # no maxDuration
    assert cfg["validation"] == {"trigger": "ALL", "rules": rules}
    assert cfg["postRun"] == {"watchWindow": window}  # no rules, no sensorTimeout
    assert cfg["job"] == {"type": "lambda", "config": {"functionName": function}}  # no payload


def test_mapping_levels(out):
    mapping = load(out / "mapping.yaml")
    assert mapping["levels"] == {"critical": {"reminder": "30m"}, "high": {"reminder": "2h"}}
    assert sorted(mapping["pipelines"]) == IDS
    for pipeline_id, entry in mapping["pipelines"].items():
        level = "critical" if pipeline_id.startswith("banking-close-") else "high"
        assert entry == {"criticality": level}


def test_output_is_deterministic(tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    render(first, "dev")
    render(second, "dev")
    files = sorted(p.relative_to(first) for p in first.rglob("*") if p.is_file())
    assert files == sorted(p.relative_to(second) for p in second.rglob("*") if p.is_file())
    for f in files:
        assert (first / f).read_bytes() == (second / f).read_bytes()


def test_environment_names_the_rollup_function_and_is_recorded(tmp_path):
    render(tmp_path, "prod")
    assert config(tmp_path, "banking-close-sin")["job"]["config"]["functionName"] == "prod-banking-rollup"
    assert (tmp_path / "environment").read_text() == "prod\n"


@pytest.mark.parametrize("environment", ["", "Dev", "dev env", "-dev", "dev/x"])
def test_rejects_a_malformed_environment(tmp_path, environment):
    with pytest.raises(ValueError, match="environment"):
        render(tmp_path, environment)
