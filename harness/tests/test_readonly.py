"""Read-only live checks against moto, with the exported control rows."""
import json
from datetime import UTC, datetime

import boto3
import pytest
from botocore.stub import Stubber

from harness import readonly as ro
from harness.env import Env
from harness.stack import names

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
