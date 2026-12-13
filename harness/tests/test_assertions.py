"""Read-only assertions, and make verify run against the exported stack."""
import json
from datetime import UTC, datetime, timedelta

import boto3

import harness.verify as hv
from harness import assertions as ha
from harness.control import Problem
from harness.events import Event
from harness.tests.test_verify import EXPORT, events, find, judged
from harness.windows import CLOSED_PREFIX, Window
from lambdas.run_calendar.handler import stop_after
from pipelines.scenario import DAILY_CDR, HOURLY, cutoff_at, expected_events

SED = "SENSOR_DEADLINE_EXPIRED"
ONE_SECOND = timedelta(seconds=1)
FIRST = datetime(2026, 12, 9, 3, 7, 28, tzinfo=UTC)  # the export's earliest event


def as_planned(k):
    return judged(k, events(k, expected_events(k.template, k.feed, k.key)))


def stop_time(k):
    return cutoff_at(k.template, k.feed, k.key).astimezone(UTC) + stop_after(k.template)


def problem(k, kind=SED, stopped=False):
    return Problem(k.pipeline, k.key, kind, cutoff_at(k.template, k.feed, k.key), 1, stopped)


def alerts(k, kind, n):
    return [Event(k.pipeline, k.key, kind, stop_time(k), "", {"problemType": SED})] * n


def alarm(name, state, t):
    return Event("INFRASTRUCTURE", "", "INFRA_ALARM", t, f"{name}: {state} \u2014 Threshold Crossed", {})


def test_config_invalid_event_fails_and_names_the_pipeline():
    assert ha.no_config_invalid(EXPORT).ok
    f = ha.no_config_invalid([*EXPORT, Event("silver-cdr-day-lon", "", "CONFIG_INVALID", FIRST, "", {})])
    assert not f.ok and "silver-cdr-day-lon" in f.saw


def test_open_sed_problem_on_a_never_key_passes_once_stopped():
    k = find(HOURLY, "never")
    v = as_planned(k)
    assert v.state == "ok"
    due = stop_time(k) + hv.SETTLE_MARGIN
    assert ha.problems_cleared([problem(k)], [v], due - ONE_SECOND).ok
    late = ha.problems_cleared([problem(k)], [v], due)
    assert not late.ok and f"{k.pipeline} {k.key} {SED}" in late.saw
    assert ha.problems_cleared([problem(k, stopped=True)], [v], due).ok


def test_open_problem_on_a_settled_completed_key_fails():
    k = find(HOURLY, "on-time")
    f = ha.problems_cleared([problem(k, "RETRY_EXHAUSTED")], [as_planned(k)], hv.settled_at(k))
    assert not f.ok and f"{k.pipeline} {k.key} RETRY_EXHAUSTED" in f.saw
    pending = hv.judge(k, [], hv.settled_at(k) - ONE_SECOND)
    assert ha.problems_cleared([problem(k, "RETRY_EXHAUSTED")], [pending], hv.settled_at(k)).ok


def test_sla_breach_problem_left_open_after_the_run_finished_fails():
    k = find(HOURLY, "slow")
    v = as_planned(k)
    assert v.state == "ok"
    assert not ha.problems_cleared([problem(k, "SLA_BREACH")], [v], hv.settled_at(k)).ok


def reminders(k, n_reminders, n_stops, now):
    v = as_planned(k)
    evs = [*alerts(k, "ALERT_REMINDER", n_reminders), *alerts(k, "REMINDERS_STOPPED", n_stops)]
    return ha.reminders_bounded(evs, [v], now), ha.reminders_stopped_once(evs, [v], now)


def test_two_reminders_then_a_stop_passes():
    k = find(HOURLY, "never")
    bounded, stopped = reminders(k, 2, 1, stop_time(k) + hv.SETTLE_MARGIN)
    assert (bounded.ok, stopped.ok) == (True, True)
    assert bounded.saw == stopped.saw == "never keys judged: 1"


def test_five_reminders_fail_the_bound():
    k = find(HOURLY, "never")
    now = stop_time(k) + hv.SETTLE_MARGIN
    assert [reminders(k, n, 1, now)[0].ok for n in (0, 1, 3, 5)] == [False, True, True, False]


def test_reminders_not_judged_before_the_stop_time():
    k = find(HOURLY, "never")
    bounded, stopped = reminders(k, 5, 0, stop_time(k) + hv.SETTLE_MARGIN - ONE_SECOND)
    assert (bounded.ok, stopped.ok, bounded.saw) == (True, True, "never keys judged: 0")


def test_exactly_one_reminders_stopped_per_stopped_never_key():
    k = find(DAILY_CDR, "never")
    now = stop_time(k) + hv.SETTLE_MARGIN
    assert [reminders(k, 2, n, now)[1].ok for n in (0, 1, 2)] == [False, True, False]


DLQ = "dev-interlock-dlq-alert-depth"


def test_alarm_inside_a_check_window_is_not_reported():
    t = FIRST + timedelta(hours=2)
    dlq = [alarm(DLQ, "ALARM", t)]
    named = Window("stop-dispatcher", t - timedelta(minutes=30), t - timedelta(minutes=5), (), (DLQ,))
    assert ha.no_unexpected_alarm(dlq, [named]).ok
    other = Window("stop-dispatcher", named.start, named.end, (), ("dev-interlock-sfn-failures",))
    f = ha.no_unexpected_alarm(dlq, [other])
    assert not f.ok and f.saw == f"{DLQ} ALARM at 2026-12-09T05:07:28Z"


def test_first_deploy_heartbeat_alarm_is_expected():
    alarms = [e for e in EXPORT if e.type == "INFRA_ALARM"]
    states = [(e.message.split(":")[0], e.message.split(" ")[1], e.at) for e in alarms]
    heartbeat = sorted((s, t) for n, s, t in states if n == "dev-interlock-watchdog-heartbeat")
    assert heartbeat == [("ALARM", datetime(2026, 12, 9, 3, 8, 47, tzinfo=UTC)),
                         ("OK", datetime(2026, 12, 9, 3, 12, 47, tzinfo=UTC))]
    assert len(alarms) == 18 and [s for n, s, t in states].count("OK") == 17
    assert min(e.at for e in EXPORT) == FIRST
    assert ha.no_unexpected_alarm(EXPORT, []).ok
    again = alarm("dev-interlock-watchdog-heartbeat", "ALARM", FIRST + timedelta(minutes=20))
    assert not ha.no_unexpected_alarm([*EXPORT, again], []).ok
    earlier = alarm(DLQ, "OK", FIRST - timedelta(minutes=30))  # the grace runs from the earliest event
    assert not ha.no_unexpected_alarm([*EXPORT, earlier], []).ok


def test_first_deploy_watchdog_composite_alarm_is_expected():
    composite = "dev-interlock-component-watchdog"
    first = [alarm(composite, "ALARM", datetime(2026, 12, 9, 3, 8, 48, tzinfo=UTC)),
             alarm(composite, "OK", datetime(2026, 12, 9, 3, 12, 48, tzinfo=UTC))]
    assert ha.no_unexpected_alarm([*EXPORT, *first], []).ok
    again = alarm(composite, "ALARM", FIRST + timedelta(minutes=20))
    f = ha.no_unexpected_alarm([*EXPORT, *first, again], [])
    assert not f.ok and f.saw == f"{composite} ALARM at 2026-12-09T03:27:28Z"
    late = alarm(composite, "ALARM", FIRST + timedelta(minutes=31))
    assert not ha.no_unexpected_alarm([*EXPORT, late], []).ok


def test_other_alarm_state_fails():
    f = ha.no_unexpected_alarm([alarm(DLQ, "INSUFFICIENT_DATA", FIRST)], [])
    assert not f.ok and "INSUFFICIENT_DATA" in f.saw


def test_verify_main_marks_keys_excluded_by_a_window_and_does_not_judge_them(stack, capsys):
    row = next(r for r in stack.scan()["Items"] if (r.get("pipelineId"), r.get("date"), r.get("eventType"))
               == ("silver-cdr-hour-nyc", "2026-12-08T22", "JOB_COMPLETED"))
    stack.delete_item(Key={"PK": row["PK"], "SK": row["SK"]})
    w = Window("stop-rollup", datetime(2026, 12, 9, 4, tzinfo=UTC), datetime(2026, 12, 9, 4, 30, tzinfo=UTC),
               ("silver-cdr-hour-nyc",), ())
    boto3.client("s3").put_object(Bucket="data", Key=f"{CLOSED_PREFIX}1796788800000-stop-rollup.json",
                                  Body=json.dumps(w.to_json()))
    # SINCE an hour before the deploy: the heartbeat ALARM at 03:08 is still expected.
    assert hv.main(["--environment", "dev", "--since", "2026-12-09T02:00:00Z"],
                   now=datetime(2026, 12, 9, 6, 10, tzinfo=UTC)) == 1
    out = capsys.readouterr().out.splitlines()
    assert ("EXCLUDED silver-cdr-hour-nyc 2026-12-08T22 (fail-once): "
            "check window stop-rollup from 2026-12-09T04:00:00Z") in out
    assert not any(line.startswith("MISMATCH silver-cdr-hour-nyc") for line in out)
    assert any(line.startswith("MISMATCH silver-cdr-hour-lax 2026-12-08T19") for line in out)
    assert any(line.startswith("ok: 7  mismatch: 1") and line.endswith("excluded: 2") for line in out)
    for name in ("no_config_invalid", "problems_cleared", "no_unexpected_alarm"):
        assert f"ok {name}" in out
    assert "ok reminders_bounded (never keys judged: 0)" in out
    assert out[-1] == "RESULT: MISMATCH"


def test_main_exits_2_on_a_malformed_window_marker(stack, capsys):
    boto3.client("s3").put_object(Bucket="data", Key=f"{CLOSED_PREFIX}bad.json", Body=b"[]")
    assert hv.main(["--environment", "dev", "--since", "2026-12-09T03:00:00Z"], now=FIRST + timedelta(hours=3)) == 2
    assert f"{CLOSED_PREFIX}bad.json is not a window marker" in capsys.readouterr().err
