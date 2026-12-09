"""Check window markers and the run keys they exclude from make verify, and
make verify run against the exported events."""
import io
import json
from datetime import UTC, datetime, timedelta

import boto3
import pytest

import harness.verify as hv
from harness import windows as hw
from harness.tests.test_verify import find, ok
from harness.verify import RunKey
from pipelines.scenario import DAILY_CDR, HOURLY
from pipelines.timing import TIMINGS

NYC = RunKey(HOURLY, "nyc", "2026-12-08T21")  # late; its period is 02:00Z
TYO = RunKey(HOURLY, "tyo", "2026-12-09T11")  # late, the same hour
NOW = datetime(2026, 12, 9, 6, 10, tzinfo=UTC)
ONE_SECOND = timedelta(seconds=1)


def at(hour, minute=0):
    return datetime(2026, 12, 9, hour, minute, tzinfo=UTC)


def window(start, end, pipelines=None, check="stop-rollup"):
    return hw.Window(check, start, end, pipelines, ())


def test_active_interval_of_each_kind_of_key():
    assert hv.active(NYC) == (at(2, 55), at(5, 5))  # data at 03:05Z, cutoff 03:50Z plus 1h15
    assert hv.active(TYO) == hv.active(NYC)
    day = find(DAILY_CDR, "on-time")  # its hours land all day: from the period start
    assert hv.active(day) == (hv.period_start(day), hv.settled_at(day))


def test_closed_window_excludes_a_key_whose_active_interval_overlaps_it():
    w = window(at(4), at(4, 30))
    assert hv.excluded_by(NYC, [w], NOW) == w
    after_settle = window(at(5, 5) + ONE_SECOND, at(5, 30))
    assert hv.excluded_by(NYC, [after_settle], NOW) is None


def test_window_before_the_first_delivery_does_not_exclude_the_key():
    start, _ = hv.active(NYC)
    before = window(at(1), start - hw.WINDOW_MARGIN - ONE_SECOND)
    assert hv.excluded_by(NYC, [before], NOW) is None
    effects_reach_it = window(at(1), start - hw.WINDOW_MARGIN)
    assert hv.excluded_by(NYC, [effects_reach_it], NOW) == effects_reach_it


def test_window_naming_one_pipeline_excludes_only_its_keys():
    w = window(at(4), at(4, 30), pipelines=(NYC.pipeline,))
    assert hv.excluded_by(NYC, [w], NOW) == w
    assert hv.excluded_by(TYO, [w], NOW) is None


def test_window_with_no_pipelines_listed_excludes_nothing_from_the_scenario_compare():
    alert_only = window(at(1), at(6), pipelines=())
    assert all(hv.excluded_by(k, [alert_only], NOW) is None for k in hv.planned(at(2), NOW))
    every = window(at(1), datetime(2026, 12, 12, tzinfo=UTC))
    assert all(hv.excluded_by(k, [every], NOW) == every for k in hv.planned(at(2), NOW))


def test_open_window_is_reported_and_verify_exits_2():
    still_open = window(at(4), None)
    assert hv.excluded_by(NYC, [still_open], NOW) == still_open
    all_ok = [ok(t) for t in sorted(TIMINGS)]
    out = io.StringIO()
    assert hv.report(all_ok, out, windows=[still_open]) == 2
    assert "a check window is open: stop-rollup since 2026-12-09T04:00:00Z" in out.getvalue()
    assert out.getvalue().splitlines()[-1] == "RESULT: NOT JUDGED"
    mismatch = hv.judge(NYC, [], NOW)
    assert hv.report([*all_ok, mismatch], io.StringIO(), windows=[still_open]) == 1
    assert hv.report(all_ok, io.StringIO(), windows=[window(at(4), at(5))]) == 0


def test_read_windows_ignores_objects_outside_the_harness_prefix(aws):
    s3 = boto3.client("s3")
    s3.create_bucket(Bucket="data")
    closed = hw.Window("unknown-channel", at(4), at(4, 30), ("silver-cdr-hour-lon",), ("dev-interlock-dlq-alert-depth",))
    still_open = window(at(5), None)
    s3.put_object(Bucket="data", Key=f"{hw.CLOSED_PREFIX}1796788800000-unknown-channel.json",
                  Body=json.dumps(closed.to_json()))
    s3.put_object(Bucket="data", Key=hw.OPEN_KEY, Body=json.dumps({**still_open.to_json(), "prior": {"x": 1}}))
    for outside in ("markers/harness/windows/a.json", "harness-old/windows/b.json", "raw/cdr/c.json"):
        s3.put_object(Bucket="data", Key=outside, Body=json.dumps(window(at(1), at(2)).to_json()))
    s3.put_object(Bucket="data", Key=f"{hw.CLOSED_PREFIX}notes.txt", Body=b"not a marker")
    calls = []
    s3.meta.events.register("before-call.s3", lambda model, **kw: calls.append(model.name))
    assert hw.read_windows(s3, "data") == [closed, still_open]
    assert calls[:2] == ["GetObject", "ListObjectsV2"]  # the lock first, then the closed markers
    s3.delete_object(Bucket="data", Key=hw.OPEN_KEY)
    assert hw.read_windows(s3, "data") == [closed]


NAIVE = '{"check": "x", "start": "2026-12-09T04:00:00", "end": null, "pipelines": null, "alarms": []}'


@pytest.mark.parametrize("body", ["not json", NAIVE])
def test_malformed_marker_is_an_error_naming_its_key(aws, body):
    s3 = boto3.client("s3")
    s3.create_bucket(Bucket="data")
    s3.put_object(Bucket="data", Key=f"{hw.CLOSED_PREFIX}bad.json", Body=body)
    with pytest.raises(ValueError, match=f"{hw.CLOSED_PREFIX}bad.json is not a window marker"):
        hw.read_windows(s3, "data")


def test_verify_main_marks_keys_excluded_by_a_window_and_does_not_judge_them(stack, capsys):
    row = next(r for r in stack.scan()["Items"] if (r.get("pipelineId"), r.get("date"), r.get("eventType"))
               == ("silver-cdr-hour-nyc", "2026-12-08T22", "JOB_COMPLETED"))
    stack.delete_item(Key={"PK": row["PK"], "SK": row["SK"]})
    w = hw.Window("stop-rollup", at(4), at(4, 30), ("silver-cdr-hour-nyc",), ())
    boto3.client("s3").put_object(Bucket="data", Key=f"{hw.CLOSED_PREFIX}1796788800000-stop-rollup.json",
                                  Body=json.dumps(w.to_json()))
    assert hv.main(["--environment", "dev", "--since", "2026-12-09T02:00:00Z"], now=NOW) == 1
    out = capsys.readouterr().out.splitlines()
    assert ("EXCLUDED silver-cdr-hour-nyc 2026-12-08T22 (fail-once): "
            "check window stop-rollup from 2026-12-09T04:00:00Z") in out
    assert not any(line.startswith("MISMATCH silver-cdr-hour-nyc") for line in out)
    assert any(line.startswith("MISMATCH silver-cdr-hour-lax 2026-12-08T19") for line in out)
    assert any(line.startswith("ok: 7  mismatch: 1") and line.endswith("excluded: 2") for line in out)
    assert out[-1] == "RESULT: MISMATCH"


def test_main_exits_2_on_a_malformed_window_marker(stack, capsys):
    boto3.client("s3").put_object(Bucket="data", Key=f"{hw.CLOSED_PREFIX}bad.json", Body=b"[]")
    assert hv.main(["--environment", "dev", "--since", "2026-12-09T03:00:00Z"], now=NOW) == 2
    assert f"{hw.CLOSED_PREFIX}bad.json is not a window marker" in capsys.readouterr().err
