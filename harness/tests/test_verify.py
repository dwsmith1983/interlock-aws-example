"""make verify: the events table judged against the scenario plan."""
import io
import json
import logging
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from botocore.exceptions import ClientError, NoCredentialsError

import harness.verify as hv
from harness.events import Event, parse_event
from harness.verify import RunKey
from pipelines.scenario import HOURLY, expected_events, run_keys, scenario
from pipelines.timing import FEEDS, TIMINGS

FIXTURE = Path(__file__).parent / "fixtures" / "events.jsonl"
EXPORT = [e for line in FIXTURE.read_text().splitlines() if (e := parse_event(json.loads(line)))]
DAILY = ("silver-cdr-day", "banking-close")
ONE_SECOND = timedelta(seconds=1)


def at(hour, minute=0, second=0):
    return datetime(2026, 12, 9, hour, minute, second, tzinfo=UTC)


def find(template, wanted):
    """The first run key from 2026-12-08 that plays the wanted scenario."""
    days = [date(2026, 12, 8) + timedelta(days=i) for i in range(10)]
    return next(RunKey(template, f, k) for d in days for f in FEEDS for k in run_keys(template, f, d)
                if scenario(template, f, k) == wanted)


def events(k, types):
    return [Event(k.pipeline, k.key, t, hv.settled_at(k), "", {}) for t in types]


def exported(feed, key):
    k = RunKey(HOURLY, feed, key)
    return k, [e for e in EXPORT if (e.pipeline, e.run_key) == (k.pipeline, k.key)]


def judged(k, evs, **kwargs):
    return hv.judge(k, evs, hv.settled_at(k), **kwargs)


def ok(template):
    k = find(template, "on-time")
    return judged(k, events(k, expected_events(template, k.feed, k.key)))


def test_exported_run_judged_from_0200z_has_nine_ok_keys_and_one_missing():
    verdicts = hv.verify(EXPORT, at(2), at(6, 10))
    done = {(v.key.pipeline, v.key.key): v for v in verdicts if v.state != "pending"}
    assert set(done) == {(e.pipeline, e.run_key) for e in EXPORT if e.run_key}
    assert len(done) == 10
    assert [v.state for v in done.values()].count("ok") == 9
    lax = done[("silver-cdr-hour-lax", "2026-12-08T19")]
    assert lax.state == "mismatch"
    assert lax.missing == Counter({"LATE_DATA_ARRIVAL": 1, "RERUN_ACCEPTED": 1, "JOB_COMPLETED": 1})


def test_exported_run_at_export_time_is_all_pending_and_exits_2():
    verdicts = hv.verify(EXPORT, at(2), at(4, 9))
    assert verdicts and {v.state for v in verdicts} == {"pending"}
    assert hv.report(verdicts, io.StringIO()) == 2


def test_default_since_drops_keys_whose_period_began_before_it():
    since = at(3, 7, 28)
    verdicts = hv.verify(EXPORT, since, at(6, 10))
    assert verdicts
    assert all(hv.period_start(v.key) >= since for v in verdicts)


def test_never_key_expects_exactly_one_sensor_deadline_expired():
    k, evs = exported("lax", "2026-12-08T18")
    sed = next(e for e in evs if e.type == "SENSOR_DEADLINE_EXPIRED")
    assert judged(k, evs).state == "ok"
    v = judged(k, [*evs, sed])
    assert (v.state, v.extra) == ("mismatch", Counter({"SENSOR_DEADLINE_EXPIRED": 1}))


def test_slow_key_needs_two_sla_breach_events():
    k = find(HOURLY, "slow")
    one = judged(k, events(k, ["SLA_WARNING", "SLA_BREACH", "JOB_COMPLETED"]))
    assert one.missing == Counter({"SLA_BREACH": 1})
    assert judged(k, events(k, ["SLA_WARNING", "SLA_BREACH", "JOB_COMPLETED", "SLA_BREACH"])).state == "ok"


# The exported late key (nyc T21), its events reversed, with more events added.
@pytest.mark.parametrize("added, state, extra, defects, released", [
    pytest.param([], "ok", {}, {}, 0, id="compared as a multiset, not a sequence"),
    pytest.param(["LATE_DATA_ARRIVAL"], "mismatch", {"LATE_DATA_ARRIVAL": 1}, {}, 0,
                 id="second late data arrival is an extra event"),
    pytest.param(["JOB_TRIGGERED", "VALIDATION_PASSED", "ALERT_REMINDER"], "ok", {}, {}, 0,
                 id="untracked events are not compared"),
    pytest.param(["RETRY_EXHAUSTED"], "mismatch", {}, {"RETRY_EXHAUSTED": 1}, 0,
                 id="defect fails a key whose expected events all arrived"),
    pytest.param(["EVALUATION_RELEASED"], "ok", {}, {}, 1, id="evaluation released is labelled and does not fail"),
])
def test_late_key_judged_by_its_tracked_event_counts(added, state, extra, defects, released):
    k, evs = exported("nyc", "2026-12-08T21")
    v = judged(k, [*evs[::-1], *events(k, added)])
    assert (v.state, v.missing, v.extra, v.defects, v.released) == (
        state, Counter(), Counter(extra), Counter(defects), released)
    out = io.StringIO()
    assert hv.report([v, ok(DAILY[0]), ok(DAILY[1])], out) == (1 if state == "mismatch" else 0)
    assert ("EVALUATION_RELEASED" in out.getvalue()) == bool(released)
    assert ("silver-cdr-hour-nyc 2026-12-08T21" in out.getvalue()) == (state == "mismatch" or bool(released))


def test_fail_once_key_with_no_job_failed_is_explained_not_a_defect():
    k, evs = exported("lon", "2026-12-09T02")
    without = [e for e in evs if e.type != "JOB_FAILED"]
    v = judged(k, without, marker_used=True)
    assert v.state == "explained"
    assert "fail-once marker was already used" in v.note
    out = io.StringIO()
    assert hv.report([v, ok(DAILY[0]), ok(DAILY[1])], out) == 0
    assert "explained: 1" in out.getvalue()
    unchecked = judged(k, without)
    assert (unchecked.state, unchecked.note) == ("mismatch", "fail-once marker not checked")
    assert judged(k, without, marker_used=False).state == "mismatch"


@pytest.mark.parametrize("template", sorted(TIMINGS))
def test_key_is_pending_until_cutoff_plus_watch_window_plus_margin(template):
    k = find(template, "on-time")
    evs = events(k, expected_events(template, k.feed, k.key))
    assert hv.judge(k, evs, hv.settled_at(k) - ONE_SECOND).state == "pending"
    assert hv.judge(k, evs, hv.settled_at(k)).state == "ok"


@pytest.mark.parametrize("template", DAILY)
def test_daily_key_whose_day_began_before_since_is_skipped(template):
    first = RunKey(template, "lon", "2026-12-09")
    since = hv.period_start(first) + timedelta(minutes=1)
    keys = [k for k in hv.planned(since, since + timedelta(days=3)) if k.pipeline == first.pipeline]
    assert first not in keys
    assert RunKey(template, "lon", "2026-12-10") in keys


def test_dst_change_skips_only_that_run_date_and_logs_it(caplog):
    since = datetime(2027, 3, 26, 12, tzinfo=UTC)
    with caplog.at_level(logging.WARNING):
        keys = hv.planned(since, datetime(2027, 3, 30, 12, tzinfo=UTC))
    lon = {k.key for k in keys if k.template == "banking-close" and k.feed == "lon"}
    assert lon == {"2027-03-29", "2027-03-30"}
    assert "2027-03-27" in caplog.text and "2027-03-28" in caplog.text
    tyo = {k.key for k in keys if k.template == "banking-close" and k.feed == "tyo"}
    assert tyo == {"2027-03-27", "2027-03-28", "2027-03-29", "2027-03-30"}
    assert {k.feed for k in keys} == set(FEEDS)


@pytest.mark.parametrize("template", sorted(TIMINGS))
def test_judged_key_always_has_time_for_its_run_row_and_schedule(template):
    k = find(template, "on-time")
    assert hv.warning_at(k) - hv.period_start(k) >= hv.CALENDAR_LAG


def result(verdicts):
    out = io.StringIO()
    return hv.report(verdicts, out), out.getvalue().splitlines()[-1]


def test_report_exits_1_on_a_mismatch_0_when_all_ok_2_when_nothing_judged():
    all_ok = [ok(t) for t in sorted(TIMINGS)]
    bad = judged(*exported("lax", "2026-12-08T19"))
    day = find(DAILY[0], "fail-once")
    unchecked = judged(day, events(day, ["JOB_COMPLETED", "SLA_MET"]))
    assert result(all_ok) == (0, "RESULT: OK")
    assert result([*all_ok, bad]) == (1, "RESULT: MISMATCH")
    assert result([bad]) == (1, "RESULT: MISMATCH")
    assert result([ok(HOURLY), unchecked, ok(DAILY[1])]) == (1, "RESULT: MISMATCH")
    assert result([ok(HOURLY)]) == (2, "RESULT: NOT JUDGED")
    assert result([]) == (2, "RESULT: NOT JUDGED")


@pytest.mark.parametrize("since", ["2026-12-09 03:00", "2026-12-09T03:00:00+09:00", "yesterday"])
def test_main_rejects_a_since_that_is_not_iso_utc(since, capsys):
    assert hv.main(["--environment", "dev", "--since", since], now=at(6)) == 2
    assert "YYYY-MM-DDTHH:MM:SSZ" in capsys.readouterr().err


def test_main_rejects_a_since_later_than_now(capsys):
    assert hv.main(["--environment", "dev", "--since", "2026-12-09T07:00:00Z"], now=at(6)) == 2
    assert "later than now" in capsys.readouterr().err


def run(monkeypatch, read):
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setattr(hv, "read_events", read)
    return hv.main(["--environment", "dev", "--since", "2026-12-09T02:00:00Z"], now=at(6, 10))


@pytest.mark.parametrize("error, shown", [
    (ClientError({"Error": {"Code": "AccessDeniedException", "Message": "arn:aws:iam::123456789012:user/x"}},
                 "Query"), "AccessDeniedException"),
    (NoCredentialsError(), "NoCredentialsError"),
])
def test_main_prints_only_the_code_of_an_aws_error(error, shown, monkeypatch, capsys):
    def read(*args):
        raise error
    assert run(monkeypatch, read) == 2
    err = capsys.readouterr().err
    assert shown in err
    assert "123456789012" not in err and "Unable to locate" not in err


def test_main_counts_defect_events_that_match_no_key(monkeypatch, capsys):
    stray = [Event("silver-cdr-hour-lax", "2026-12-08T10", t, at(5), "", {}) for t in ("RETRY_EXHAUSTED", "JOB_FAILED")]
    stray += [Event("", "", "INFRA_FAILURE", at(5), "", {}), Event("", "", "SFN_TIMEOUT", at(1), "", {})]
    assert run(monkeypatch, lambda *args: [*EXPORT, *stray]) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("SINCE 2026-12-09T02:00:00Z")
    assert any(line.startswith("MISMATCH silver-cdr-hour-lax 2026-12-08T19") for line in out)
    assert "2 defect events at or after SINCE match no judged or pending key" in out
    assert out[-1] == "RESULT: MISMATCH"
