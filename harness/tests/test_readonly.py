"""Read-only live checks against moto."""
import json
from datetime import UTC, datetime

import boto3
import pytest

from harness import readonly as ro
from harness.env import Env
from harness.stack import names

NOW = datetime(2026, 12, 9, 3, 30, tzinfo=UTC)
ROLE = "dev-interlock-watchdog"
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
