"""Check watchdog-heartbeat against moto, with CloudWatch cut down to the heartbeat alarm."""
import json
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import boto3
import pytest

from harness import changing as ch
from harness.tests.test_changing import CLOSED, START, Clock, env, objects, recording
from harness.tests.test_readonly import TRUST, item
from harness.windows import OPEN_KEY, Window, holds_alarm, read_windows

RULE, ALARM = "dev-interlock-watchdog", "dev-interlock-watchdog-heartbeat"
COMPOSITE = "dev-interlock-component-watchdog"
SLACK = f"look in Slack for the {COMPOSITE} INFRA_ALARM message, whose reason names {ALARM}"
STALL = "a rate() rule can stall after it is enabled; disable and enable dev-interlock-watchdog again"
WENT = (f"{ALARM} went to ALARM 0:10:00 after the disable and back to OK 0:05:00 after the enable, "
        f"and {COMPOSITE} with it")


class Alarms:
    """CloudWatch cut down to the heartbeat alarm and the watchdog composite:
    their states, which the test's tick moves, and the heartbeat's
    StateUpdate history. As in CloudWatch, composites come back only when
    AlarmTypes asks for them."""

    def __init__(self, periods=3):
        self.alarm = {"AlarmName": ALARM, "StateValue": "OK", "EvaluationPeriods": periods, "Period": 300}
        self.composite = {"AlarmName": COMPOSITE, "StateValue": "OK"}
        self.history = []

    def describe_alarms(self, AlarmNames, AlarmTypes=("MetricAlarm",)):
        return {"MetricAlarms": [dict(self.alarm)] if ALARM in AlarmNames and "MetricAlarm" in AlarmTypes else [],
                "CompositeAlarms": [dict(self.composite)]
                if self.composite and COMPOSITE in AlarmNames and "CompositeAlarm" in AlarmTypes else []}

    def get_paginator(self, operation):
        assert operation == "describe_alarm_history"
        return SimpleNamespace(paginate=lambda **kw: [{"AlarmHistoryItems": [
            h for h in self.history if h["AlarmName"] == kw["AlarmName"] and kw["StartDate"] <= h["Timestamp"] <= kw["EndDate"]]}])


def row(state, at, n=0):
    """An INFRA_ALARM row as the event-sink writes it, at the second of at."""
    ms = int(at.replace(microsecond=0).timestamp() * 1000)
    boto3.resource("dynamodb").Table("dev-interlock-events").put_item(Item={
        "PK": "PIPELINE#INFRASTRUCTURE", "SK": f"{ms}#INFRA_ALARM#{state}{n}", "eventType": "INFRA_ALARM",
        "pipelineId": "INFRASTRUCTURE", "date": "", "timestamp": ms, "message": f"{ALARM}: {state} after no invocations"})


def watchdog(clock, alarms, alarm_after=10, ok_after=5, rows=lambda state, at: row(state, at),
             history=lambda state: True, composite=lambda state: True):
    """The watchdog's schedule as a tick: alarm_after minutes after the rule
    is disabled the alarm goes to ALARM, ok_after minutes after it is enabled
    again back to OK (None: never). Each change moves the composite with it
    when composite passes its state, and writes, when history passes its
    state, its history item and, through rows, its INFRA_ALARM rows."""
    rules, ticks = boto3.client("events"), {"DISABLED": 0, "ENABLED": 0}

    def change(state):
        at = clock.t - timedelta(seconds=20, milliseconds=600)  # during the minute just slept
        alarms.alarm["StateValue"] = state
        if composite(state):
            alarms.composite["StateValue"] = state
        if history(state):
            alarms.history.append(item(ALARM, at, state))
        rows(state, at)

    def tick():
        state = rules.describe_rule(Name=RULE)["State"]
        ticks[state] += 1
        if state == "DISABLED" and ticks[state] == alarm_after:
            change("ALARM")
        if state == "ENABLED" and alarms.alarm["StateValue"] == "ALARM" and ticks[state] == ok_after:
            change("OK")
    return tick


@pytest.fixture
def heartbeat(aws):
    """The rollup function naming the bucket, the bucket, the watchdog rule, the events table and the alarm."""
    role = boto3.client("iam").create_role(RoleName="r", AssumeRolePolicyDocument=json.dumps(TRUST))["Role"]["Arn"]
    boto3.client("lambda").create_function(
        FunctionName="dev-cdr-rollup-hour", Runtime="python3.12", Role=role, Handler="h.h", Code={"ZipFile": b"x"},
        Environment={"Variables": {"S3_BUCKET": "data", "INTERLOCK_CONTROL_TABLE": "dev-interlock-control"}})
    boto3.client("s3").create_bucket(Bucket="data")
    boto3.client("events").put_rule(Name=RULE, ScheduleExpression="rate(5 minutes)")
    boto3.resource("dynamodb").create_table(
        TableName="dev-interlock-events", BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("PK", "SK")])
    return Clock(), Alarms()


def heartbeat_env(clock, alarms, calls=None):
    client = recording(calls, "before-call.events") if calls is not None else boto3.client
    return replace(env(clock), client=lambda s: alarms if s == "cloudwatch" else client(s))


def rule_state():
    return boto3.client("events").describe_rule(Name=RULE)["State"]


@pytest.mark.parametrize(("arrange", "refusal"), [
    (lambda alarms: boto3.client("events").disable_rule(Name=RULE),
     "^the dev-interlock-watchdog rule is DISABLED, not ENABLED; enable it first$"),
    (lambda alarms: alarms.alarm.update(StateValue="ALARM"),
     "^dev-interlock-watchdog-heartbeat is ALARM, not OK; run the check once it is OK$"),
    (lambda alarms: alarms.composite.update(StateValue="ALARM"),
     "^dev-interlock-component-watchdog is ALARM, not OK; run the check once it is OK$"),
    (lambda alarms: setattr(alarms, "composite", None),
     "^no composite alarm dev-interlock-component-watchdog: deploy an Interlock with component composite alarms first$")])
def test_heartbeat_refuses_before_any_change(heartbeat, arrange, refusal):
    clock, alarms = heartbeat
    arrange(alarms)
    before, calls = rule_state(), []
    with pytest.raises(ValueError, match=refusal):
        ch.watchdog_heartbeat(heartbeat_env(clock, alarms, calls))
    assert rule_state() == before and objects() == {}
    assert not {"DisableRule", "EnableRule"} & set(calls)


def test_heartbeat_disables_the_rule_then_enables_it_and_passes(heartbeat):
    clock, alarms = heartbeat
    base, seen, calls = watchdog(clock, alarms), [], []
    clock.tick = lambda: (seen.append(objects()), base())
    r = ch.watchdog_heartbeat(heartbeat_env(clock, alarms, calls))
    assert r.ok and r.judged, r.saw
    assert r.saw == f"{WENT}, one INFRA_ALARM row for each change; {SLACK}"
    assert [c for c in calls if c in ("DisableRule", "EnableRule")] == ["DisableRule", "EnableRule"]
    assert rule_state() == "ENABLED" and clock.slept == [60] * 15
    opened = Window(ch.HEARTBEAT, START, None, None, (ALARM, COMPOSITE)).to_json()
    assert seen[0] == {OPEN_KEY: {**opened, "prior": {"state": "ENABLED"}}}
    assert list(objects()) == [f"{CLOSED}watchdog-heartbeat.json"]


def test_heartbeat_window_holds_the_watchdog_composite_alarm(heartbeat):
    clock, alarms = heartbeat
    clock.tick = watchdog(clock, alarms)
    assert ch.watchdog_heartbeat(heartbeat_env(clock, alarms)).ok
    windows = read_windows(boto3.client("s3"), "data")
    assert holds_alarm(windows, COMPOSITE, START + timedelta(minutes=10))


def test_heartbeat_fails_and_enables_the_rule_when_the_composite_does_not_alarm(heartbeat):
    clock, alarms = heartbeat
    clock.tick = watchdog(clock, alarms, composite=lambda state: False)
    r = ch.watchdog_heartbeat(heartbeat_env(clock, alarms))
    assert not r.ok
    assert r.saw == (f"{ALARM} went to ALARM 0:10:00 after the disable, but {COMPOSITE} not in ALARM within "
                     "0:05:00 of it; dev-interlock-watchdog is enabled again")
    assert rule_state() == "ENABLED" and clock.slept == [60] * 15


def test_heartbeat_fails_when_the_composite_does_not_return_to_ok(heartbeat):
    clock, alarms = heartbeat
    clock.tick = watchdog(clock, alarms, composite=lambda state: state == "ALARM")
    r = ch.watchdog_heartbeat(heartbeat_env(clock, alarms))
    assert not r.ok
    assert r.saw == (f"{ALARM} went to ALARM 0:10:00 after the disable and back to OK 0:05:00 after the enable, "
                     f"but {COMPOSITE} not OK within 0:05:00 of it; {SLACK}")
    assert rule_state() == "ENABLED" and clock.slept == [60] * 20


@pytest.mark.parametrize(("periods", "timeout"), [(3, 35), (4, 40)])
def test_heartbeat_fails_and_enables_the_rule_when_no_alarm_comes(heartbeat, periods, timeout):
    clock, alarms = heartbeat
    alarms.alarm["EvaluationPeriods"] = periods
    clock.tick = watchdog(clock, alarms, alarm_after=None)
    r = ch.watchdog_heartbeat(heartbeat_env(clock, alarms))
    assert not r.ok and r.saw == f"no ALARM within {timedelta(minutes=timeout)}; dev-interlock-watchdog is enabled again"
    assert rule_state() == "ENABLED" and clock.slept == [60] * timeout


def test_heartbeat_fails_with_the_stall_hint_when_no_ok_comes(heartbeat):
    clock, alarms = heartbeat
    clock.tick = watchdog(clock, alarms, ok_after=None)
    r = ch.watchdog_heartbeat(heartbeat_env(clock, alarms))
    assert not r.ok
    assert r.saw == f"{ALARM} went to ALARM 0:10:00 after the disable, but no OK within 0:15:00 of the enable: {STALL}; {SLACK}"
    assert rule_state() == "ENABLED" and clock.slept == [60] * 25


def twice(state, at):
    row(state, at)
    row(state, at, 1)


@pytest.mark.parametrize(("rows", "problem"), [
    (lambda state, at: state == "ALARM" and row(state, at),
     f"INFRA_ALARM rows ALARM, not one ALARM and one OK; not recorded: {ALARM} at 2026-12-09T04:14:39Z"),
    (twice, ("INFRA_ALARM rows ALARM, ALARM, OK, OK, not one ALARM and one OK; recorded more than once: "
             f"{ALARM} at 2026-12-09T04:09:39Z x2, {ALARM} at 2026-12-09T04:14:39Z x2")),
    (lambda state, at: row(state, at + timedelta(seconds=2)),
     f"not recorded: {ALARM} at 2026-12-09T04:09:39Z, {ALARM} at 2026-12-09T04:14:39Z")])
def test_heartbeat_fails_when_the_rows_do_not_match_the_alarm_history(heartbeat, rows, problem):
    clock, alarms = heartbeat
    clock.tick = watchdog(clock, alarms, rows=rows)
    r = ch.watchdog_heartbeat(heartbeat_env(clock, alarms))
    assert not r.ok
    assert r.saw == f"{WENT}; {problem}; {SLACK}"
    assert rule_state() == "ENABLED" and clock.slept == [60] * 20


def test_heartbeat_waits_for_a_row_that_is_late(heartbeat):
    clock, alarms = heartbeat
    late = []

    def rows(state, at):
        if state == "OK":
            late.append(at)
        else:
            row(state, at)

    base = watchdog(clock, alarms, rows=rows)
    clock.tick = lambda: (base(), len(clock.slept) == 17 and row("OK", late[0]))
    r = ch.watchdog_heartbeat(heartbeat_env(clock, alarms))
    assert r.ok, r.saw
    assert clock.slept == [60] * 17


def test_check_restore_enables_the_rule_from_the_marker_alone(heartbeat):
    clock, _ = heartbeat
    boto3.client("events").disable_rule(Name=RULE)
    opened = Window(ch.HEARTBEAT, START, None, None, (ALARM,))
    boto3.client("s3").put_object(Bucket="data", Key=OPEN_KEY, Body=json.dumps(
        {**opened.to_json(), "prior": {"state": "ENABLED"}}))
    assert ch.restore_open(env(clock)).ok
    assert rule_state() == "ENABLED" and list(objects()) == [f"{CLOSED}watchdog-heartbeat.json"]


@pytest.mark.parametrize("state", ["enabled", "DISABLED"])
def test_check_restore_refuses_a_recorded_rule_state_other_than_enabled(heartbeat, state):
    clock, _ = heartbeat
    boto3.client("events").disable_rule(Name=RULE)
    opened = Window(ch.HEARTBEAT, START, None, None, (ALARM,))
    boto3.client("s3").put_object(Bucket="data", Key=OPEN_KEY, Body=json.dumps(
        {**opened.to_json(), "prior": {"state": state}}))
    with pytest.raises(ch.RestoreFailed, match="restoring watchdog-heartbeat failed"):
        ch.restore_open(env(clock))
    assert rule_state() == "DISABLED" and list(objects()) == [OPEN_KEY]


def test_heartbeat_fails_when_the_alarm_history_is_not_one_alarm_and_one_ok(heartbeat):
    clock, alarms = heartbeat
    clock.tick = watchdog(clock, alarms, history=lambda state: state == "ALARM")  # both rows, no OK in the history
    r = ch.watchdog_heartbeat(heartbeat_env(clock, alarms))
    assert not r.ok
    assert r.saw == f"{WENT}; alarm history ALARM, not one ALARM and one OK; {SLACK}"
    assert clock.slept == [60] * 20


def test_heartbeat_stopped_during_the_hold_enables_the_rule_and_closes_the_window(heartbeat):
    clock, alarms = heartbeat
    base = watchdog(clock, alarms)

    def tick():
        base()
        if len(clock.slept) == 3:
            raise KeyboardInterrupt

    clock.tick = tick
    with pytest.raises(KeyboardInterrupt):
        ch.watchdog_heartbeat(heartbeat_env(clock, alarms))
    assert rule_state() == "ENABLED" and list(objects()) == [f"{CLOSED}watchdog-heartbeat.json"]
