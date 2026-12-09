"""moto tables and a bucket loaded from the exported run."""
import json
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

import harness.verify as hv

FIXTURES = Path(__file__).parent / "fixtures"
KEYS = [{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}]


def rows(name):
    return [json.loads(line) for line in (FIXTURES / name).read_text().splitlines()]


@pytest.fixture
def aws(monkeypatch):
    for name, value in {"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x",
                        "AWS_DEFAULT_REGION": "us-east-1", "AWS_REGION": "us-east-1"}.items():
        monkeypatch.setenv(name, value)
    with mock_aws():
        yield


@pytest.fixture
def control(aws):
    """The control table with its live index."""
    t = boto3.resource("dynamodb").create_table(
        TableName="dev-interlock-control", BillingMode="PAY_PER_REQUEST", KeySchema=KEYS,
        AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("PK", "SK", "live")],
        GlobalSecondaryIndexes=[{"IndexName": "live", "KeySchema": [{"AttributeName": "live", "KeyType": "HASH"}],
                                 "Projection": {"ProjectionType": "ALL"}}])
    for r in rows("control.jsonl"):
        t.put_item(Item=r)
    return t


@pytest.fixture
def stack(control, monkeypatch):
    """Control table, events table and data bucket, found by a stubbed discover."""
    events = boto3.resource("dynamodb").create_table(
        TableName="dev-interlock-events", BillingMode="PAY_PER_REQUEST", KeySchema=KEYS,
        AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("PK", "SK")])
    for r in rows("events.jsonl"):
        events.put_item(Item=r)
    boto3.client("s3").create_bucket(Bucket="data")
    monkeypatch.setattr(hv, "discover", lambda client, n: ("data", control.name))
    return events
