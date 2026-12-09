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
def stack(aws, monkeypatch):
    """Events table and data bucket, found by a stubbed discover."""
    events = boto3.resource("dynamodb").create_table(
        TableName="dev-interlock-events", BillingMode="PAY_PER_REQUEST", KeySchema=KEYS,
        AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("PK", "SK")])
    for r in rows("events.jsonl"):
        events.put_item(Item=r)
    boto3.client("s3").create_bucket(Bucket="data")
    monkeypatch.setattr(hv, "discover", lambda client, n: ("data", "dev-interlock-control"))
    return events
