"""Read-only live checks against moto, with the exported control rows."""
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import boto3
import pytest
from botocore.stub import Stubber

from harness import readonly as ro
from harness.env import Env
from harness.events import parse_event
from harness.stack import names
from harness.tests.conftest import KEYS, rows
from harness.windows import Window

NOW = datetime(2026, 12, 9, 3, 30, tzinfo=UTC)
ROLE = "dev-interlock-watchdog"
BUS = "dev-interlock-events"
RULES = {"alert_events": ("dev-interlock-alert-events", BUS), "cw_alarm_alert": ("dev-interlock-cw-alarm-alert", None),
         "sns_high": ("dev-interlock-sns-high", BUS)}
TRIGGERED = {"Namespace": "AWS/Events", "MetricName": "TriggeredRules"}
FAILED = {"Namespace": "AWS/Events", "MetricName": "FailedInvocations"}
TRUST = {"Version": "2012-10-17", "Statement": [
    {"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}]}


def env(client=boto3.client):
    return Env(names("dev"), "us-east-1", client, boto3.resource, lambda: NOW, lambda s: pytest.fail("a read slept"))


def doc(*statements):
    return {"Version": "2012-10-17", "Statement": list(statements)}


def allow(*actions, sid="S"):
    return {"Sid": sid, "Effect": "Allow", "Action": list(actions), "Resource": "*"}


@pytest.fixture
def iam(aws):
    client = boto3.client("iam")
    client.create_role(RoleName=ROLE, AssumeRolePolicyDocument=json.dumps(TRUST))
    return client


def test_allows_matches_exact_action():
    assert ro.allows(doc(allow("dynamodb:Query", "dynamodb:Scan")), "dynamodb:Scan")
    assert not ro.allows(doc(allow("dynamodb:Query", "dynamodb:ScanTable")), "dynamodb:Scan")


def test_allows_matches_service_wildcard():
    assert ro.allows(doc(allow("dynamodb:*")), "dynamodb:Scan")
    assert ro.allows(doc(allow("DynamoDB:S*")), "dynamodb:Scan")
    assert not ro.allows(doc(allow("dynamodb:Get*", "s3:*")), "dynamodb:Scan")


def test_allows_matches_star():
    assert ro.allows(doc(allow("*")), "dynamodb:Scan")


def test_allows_matches_not_action_that_leaves_the_action_out():
    assert ro.allows(doc({"Effect": "Allow", "NotAction": "s3:*", "Resource": "*"}), "dynamodb:Scan")
    assert not ro.allows(doc({"Effect": "Allow", "NotAction": ["dynamodb:*"], "Resource": "*"}), "dynamodb:Scan")


def test_allows_ignores_deny_statements():
    assert not ro.allows(doc({"Effect": "Deny", "Action": "dynamodb:Scan", "Resource": "*"}), "dynamodb:Scan")


def test_allows_reads_a_single_statement_that_is_not_a_list():
    policy = {"Version": "2012-10-17", "Statement": {"Effect": "Allow", "Action": "dynamodb:Scan", "Resource": "*"}}
    assert ro.allows(policy, "dynamodb:Scan")


def test_watchdog_policy_passes_with_query_and_getitem_only(iam):
    iam.put_role_policy(RoleName=ROLE, PolicyName="dynamodb-mixed",
                        PolicyDocument=json.dumps(doc(allow("dynamodb:Query", "dynamodb:GetItem"))))
    r = ro.watchdog_policy(env())
    assert r.ok, r.saw
    assert "dynamodb-mixed" in r.saw


def test_watchdog_policy_fails_and_names_the_policy_that_allows_scan(iam):
    iam.put_role_policy(RoleName=ROLE, PolicyName="dynamodb-mixed",
                        PolicyDocument=json.dumps(doc(allow("dynamodb:Query"))))
    iam.put_role_policy(RoleName=ROLE, PolicyName="extra",
                        PolicyDocument=json.dumps(doc(allow("dynamodb:Query"), allow("dynamodb:*", sid="Broad"))))
    r = ro.watchdog_policy(env())
    assert not r.ok
    assert "extra" in r.saw and "Broad" in r.saw and "dynamodb:*" in r.saw
    assert "Resource" not in r.saw and "dynamodb:Query" not in r.saw


def test_watchdog_policy_reads_attached_policies_too(iam):
    arn = iam.create_policy(PolicyName="wide", PolicyDocument=json.dumps(doc(allow("*", sid="All"))))["Policy"]["Arn"]
    iam.attach_role_policy(RoleName=ROLE, PolicyArn=arn)
    r = ro.watchdog_policy(env())
    assert not r.ok
    assert "wide" in r.saw and "All" in r.saw


def dims(key, bus=True):
    rule, rule_bus = RULES[key]
    on_bus = [{"Name": "EventBusName", "Value": rule_bus}] if bus and rule_bus else []
    return [{"Name": "RuleName", "Value": rule}, *on_bus]


def rule_env(alarms, metrics, watched=FAILED):
    """Rules in moto; alarms and metrics stubbed, since moto has no AWS/Events
    metrics. alarms and metrics map a rule key to its dimensions, or a metric to None."""
    events = boto3.client("events")
    events.create_event_bus(Name=BUS)
    for rule, bus in RULES.values():
        events.put_rule(Name=rule, EventBusName=bus or "default", EventPattern=json.dumps({"source": ["interlock"]}))
    cw = boto3.client("cloudwatch")
    stub = Stubber(cw)
    stub.add_response("describe_alarms", {"MetricAlarms": [
        {"AlarmName": f"dev-interlock-rule-{k}-failed-invocations", **watched, "Dimensions": d}
        for k, d in alarms.items()]})
    for key, (rule, _) in RULES.items():
        found = [] if metrics[key] is None else [{**TRIGGERED, "Dimensions": metrics[key]}]
        stub.add_response("list_metrics", {"Metrics": found},
                          {**TRIGGERED, "Dimensions": [{"Name": "RuleName", "Value": rule}]})
    stub.activate()
    return env(lambda s: cw if s == "cloudwatch" else boto3.client(s))


EVERY = {k: dims(k) for k in RULES}


def test_rule_dimensions_pass_when_alarm_uses_bus_and_rule(aws):
    r = ro.rule_dimensions(rule_env(EVERY, EVERY))
    assert r.ok and r.judged, r.saw
    assert "3 of 3 rules matched" in r.saw and all(rule in r.saw for rule, _ in RULES.values())


def test_rule_dimensions_fail_when_alarm_has_rule_name_only(aws):
    r = ro.rule_dimensions(rule_env({**EVERY, "alert_events": dims("alert_events", bus=False)}, EVERY))
    assert not r.ok
    assert r.saw.startswith("dev-interlock-alert-events: alarm {RuleName=dev-interlock-alert-events}")


def test_rule_dimensions_fail_when_a_rule_has_no_alarm(aws):
    r = ro.rule_dimensions(rule_env({k: dims(k) for k in RULES if k != "sns_high"}, EVERY))
    assert not r.ok
    assert "dev-interlock-sns-high has no alarm dev-interlock-rule-sns_high-failed-invocations" in r.saw


def test_rule_dimensions_fail_when_the_alarm_watches_another_metric(aws):
    r = ro.rule_dimensions(rule_env(EVERY, EVERY, watched={"Namespace": "AWS/Events", "MetricName": "Invocations"}))
    assert not r.ok
    assert "dev-interlock-rule-alert_events-failed-invocations watches AWS/Events Invocations" in r.saw


def test_rule_dimensions_report_a_rule_with_no_metric_yet_as_not_judged(aws):
    r = ro.rule_dimensions(rule_env(EVERY, {**EVERY, "sns_high": None}))
    assert r.ok and r.judged, r.saw
    assert "2 of 3 rules matched" in r.saw and "not checked: dev-interlock-sns-high" in r.saw


def test_rule_dimensions_with_no_metric_for_any_rule_is_not_judged(aws):
    r = ro.rule_dimensions(rule_env(EVERY, dict.fromkeys(RULES)))
    assert r.ok and not r.judged, r.saw
    assert "0 of 3 rules matched" in r.saw


@pytest.fixture
def found(control, monkeypatch):
    """The control table, found through a stubbed stack.discover."""
    monkeypatch.setattr(ro, "discover", lambda client, n: ("data", control.name))
    return control


def test_config_index_passes_with_fifteen_live_configs(found):
    r = ro.config_index(env())
    assert r.ok, r.saw
    assert r.saw == "15 live configs, the rendered pipelines"


def test_config_index_fails_on_a_missing_id(found):
    found.delete_item(Key={"PK": "PIPELINE#banking-close-tyo", "SK": "CONFIG"})
    r = ro.config_index(env())
    assert not r.ok
    assert r.saw == "missing banking-close-tyo"


EXPORT = [e for r in rows("events.jsonl") if (e := parse_event(r))]
ALARMS = sorted((e for e in EXPORT if e.type == "INFRA_ALARM"), key=lambda e: e.at)
FIRST, LATE = ALARMS[0].at, datetime(2026, 12, 9, 4, 30, tzinfo=UTC)
SNS_HIGH = "dev-interlock-rule-sns_high-failed-invocations at 2026-12-09T03:07:28Z"
DLQ = "dev-interlock-dlq-alert-depth"


def item(name, t, state="OK", kind="MetricAlarm"):
    return {"AlarmName": name, "AlarmType": kind, "Timestamp": t, "HistoryItemType": "StateUpdate",
            "HistorySummary": f"Alarm updated to {state}", "HistoryData": json.dumps({"newState": {"stateValue": state}})}


HISTORY = [item(name, e.at + timedelta(milliseconds=400), rest.split(" ", 1)[0])
           for e in ALARMS for name, _, rest in [e.message.partition(": ")]]


def test_match_transitions_pairs_each_history_item_with_one_row():
    assert ro.match_transitions(HISTORY, ALARMS) == ([], [])


def test_unrecorded_transition_is_listed():
    assert ro.match_transitions(HISTORY, ALARMS[1:]) == ([SNS_HIGH], [])


def test_transition_recorded_twice_is_listed():
    assert ro.match_transitions(HISTORY, [*ALARMS, ALARMS[0]]) == ([], [f"{SNS_HIGH} x2"])


def test_row_time_may_be_one_second_off_the_transition_with_the_same_state():
    name, row = HISTORY[0]["AlarmName"], ALARMS[0]
    for ms, matched in ((0, True), (1999, True), (-1000, True), (2000, False), (-1001, False)):
        unrecorded, _ = ro.match_transitions([item(name, row.at + timedelta(milliseconds=ms))], [row])
        assert (unrecorded == []) is matched, ms
    assert ro.match_transitions([item(name, row.at, "ALARM")], [row]) == ([SNS_HIGH], [])


@pytest.fixture
def loaded(stack, control, monkeypatch):
    """The exported events and control rows and the data bucket, found through a stubbed discover."""
    monkeypatch.setattr(ro, "discover", lambda client, n: ("data", control.name))
    return stack


def stubbed(cw, now=NOW):
    return replace(env(lambda s: cw if s == "cloudwatch" else boto3.client(s)), now=lambda: now)


def history_env(history):
    cw = boto3.client("cloudwatch")
    stub = Stubber(cw)
    stub.add_response("describe_alarm_history", {"AlarmHistoryItems": history},
                      {"AlarmTypes": ["MetricAlarm", "CompositeAlarm"], "HistoryItemType": "StateUpdate",
                       "StartDate": FIRST, "EndDate": LATE})
    stub.activate()
    return stubbed(cw, LATE)


def test_alarm_history_passes_on_the_export_and_skips_other_and_recent_alarms(loaded):
    extra = [item("prod-interlock-sfn-failures", FIRST + timedelta(minutes=5)), item(DLQ, LATE - timedelta(minutes=5))]
    r = ro.alarm_history(history_env([*HISTORY, *extra]))
    assert r.ok and r.judged, r.saw
    assert r.did[0] == "SINCE 2026-12-09T03:07:28Z (the earliest event)"
    assert r.saw == "18 transitions checked; 1 from the last 15 minutes not checked"


def test_alarm_history_fails_on_a_transition_with_no_row(loaded):
    r = ro.alarm_history(history_env([*HISTORY, item(DLQ, datetime(2026, 12, 9, 3, 40, tzinfo=UTC))]))
    assert not r.ok
    assert r.saw.startswith(f"not recorded: {DLQ} at 2026-12-09T03:40:00Z")


def test_alarm_history_reads_composite_alarms_and_fails_on_one_with_no_row(loaded):
    composite = "dev-interlock-component-watchdog"
    r = ro.alarm_history(history_env([*HISTORY, item(composite, FIRST + timedelta(minutes=5), "ALARM", "CompositeAlarm")]))
    assert not r.ok
    assert r.saw.startswith(f"not recorded: {composite} at 2026-12-09T03:12:28Z")


def test_alarm_history_skips_a_transition_in_a_check_window_naming_the_alarm(loaded):
    t = datetime(2026, 12, 9, 3, 40, tzinfo=UTC)
    for alarms, ok in ((("dev-interlock-watchdog-heartbeat",), False), ((DLQ,), True)):
        window = Window("stop-alerts", t - timedelta(minutes=10), t - timedelta(minutes=5), None, alarms)
        boto3.client("s3").put_object(Bucket="data", Key="harness/windows/1-stop-alerts.json",
                                      Body=json.dumps(window.to_json()))
        r = ro.alarm_history(history_env([*HISTORY, item(DLQ, t)]))
        assert r.ok is ok, r.saw
    assert "1 in a check window not checked" in r.saw


def test_since_checks_on_an_empty_events_table_are_not_judged(aws):
    boto3.resource("dynamodb").create_table(
        TableName="dev-interlock-events", BillingMode="PAY_PER_REQUEST", KeySchema=KEYS,
        AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("PK", "SK")])
    cw = boto3.client("cloudwatch")
    Stubber(cw).activate()  # any CloudWatch call fails
    for check in (ro.alarm_history, ro.sns_topics):
        r = check(stubbed(cw))
        assert r.ok and not r.judged
        assert r.saw == "no events in dev-interlock-events, nothing to judge"


def capacity_env(table_sums, index_sums):
    cw = boto3.client("cloudwatch")
    stub = Stubber(cw)
    table = [{"Name": "TableName", "Value": "dev-interlock-control"}]
    for dims, sums in ((table, table_sums), ([*table, {"Name": "GlobalSecondaryIndexName", "Value": "live"}], index_sums)):
        stub.add_response("get_metric_statistics", {"Datapoints": [{"Timestamp": NOW, "Sum": s} for s in sums]},
                          {"Namespace": "AWS/DynamoDB", "MetricName": "ConsumedReadCapacityUnits", "Dimensions": dims,
                           "StartTime": NOW - timedelta(hours=1), "EndTime": NOW, "Period": 300, "Statistics": ["Sum"]})
    stub.activate()
    return stubbed(cw)


def test_read_capacity_sums_the_hour_for_table_and_index(found):
    r = ro.read_capacity(capacity_env([120.0, 30.5], [4.0]))
    assert r.ok and r.judged
    assert r.saw == "table dev-interlock-control 150.5 RCU, index live 4 RCU in the last hour"


def test_read_capacity_with_no_datapoints_is_shown_not_failed(found):
    r = ro.read_capacity(capacity_env([], []))
    assert r.ok and r.judged
    assert r.saw == "table dev-interlock-control no datapoints, index live no datapoints in the last hour"


def sns_env(levels, now=LATE, missing=()):
    """Level rules in moto, but those named in missing. Each level maps to its
    Invocations and FailedInvocations sums, or None for no Invocations datapoints;
    critical defaults to (0, 0)."""
    events, cw = boto3.client("events"), boto3.client("cloudwatch")
    events.create_event_bus(Name=BUS)
    stub = Stubber(cw)
    for level, sums in sorted({"critical": (0, 0), **levels}.items()):
        rule = f"dev-interlock-sns-{level}"
        if level in missing:
            continue
        events.put_rule(Name=rule, EventBusName=BUS, EventPattern=json.dumps({"source": ["interlock"]}))
        on_rule = [{"Name": "EventBusName", "Value": BUS}, {"Name": "RuleName", "Value": rule}]
        for metric, value in zip(("Invocations", "FailedInvocations"), sums or (None,)):
            stub.add_response("get_metric_statistics",
                              {"Datapoints": [] if value is None else [{"Timestamp": now, "Sum": value}]},
                              {"Namespace": "AWS/Events", "MetricName": metric, "Dimensions": on_rule,
                               "StartTime": FIRST, "EndTime": now, "Period": 3600, "Statistics": ["Sum"]})
    stub.activate()
    return stubbed(cw, now)


def test_sns_topics_pass_when_invocations_equal_the_event_count(loaded):
    r = ro.sns_topics(sns_env({"high": (6, 0)}))
    assert r.ok and r.judged, r.saw
    assert r.saw == ("critical: 0 invocations, 0 events (0 settled), 0 failed; "
                     "high: 6 invocations, 6 events (6 settled), 0 failed")


def test_sns_topics_fail_on_failed_invocations(loaded):
    r = ro.sns_topics(sns_env({"high": (6, 1)}))
    assert not r.ok
    assert r.saw.endswith("FAILED: failed invocations")


def test_sns_topics_fail_when_the_rule_saw_fewer_events(loaded):
    r = ro.sns_topics(sns_env({"high": (5, 0)}))
    assert not r.ok
    assert r.saw.endswith("FAILED: fewer invocations than settled events")


def test_sns_topics_leave_the_last_fifteen_minutes_to_metric_lag(loaded):
    r = ro.sns_topics(sns_env({"high": (3, 0)}, now=datetime(2026, 12, 9, 4, 12, tzinfo=UTC)))
    assert r.ok, r.saw
    assert "6 events (3 settled)" in r.saw


def test_sns_topics_fail_when_a_rule_with_settled_events_was_never_invoked(loaded):
    r = ro.sns_topics(sns_env({"high": None}))
    assert not r.ok
    assert r.saw.endswith("high: FAILED: rule never invoked, 6 settled events")


def test_sns_topics_level_with_no_invocations_and_no_events_is_not_judged(loaded):
    r = ro.sns_topics(sns_env({"critical": None, "high": (6, 0)}))
    assert r.ok and not r.judged, r.saw
    assert r.saw.startswith("critical: no Invocations datapoints and no settled events, not judged; high: 6")


def test_sns_topics_fail_when_a_level_has_no_rule(loaded):
    r = ro.sns_topics(sns_env({"high": (6, 0)}, missing=("critical",)))
    assert not r.ok
    assert r.saw.startswith("critical: FAILED: no rule dev-interlock-sns-critical")
