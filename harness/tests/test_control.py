"""Control table reads and stack discovery, against the exported control rows."""
from datetime import UTC, datetime

import boto3
import pytest
from botocore.stub import Stubber

from harness import control as hc
from harness.stack import discover, names, pipeline_ids

LAX = "silver-cdr-hour-lax"
SED = "SENSOR_DEADLINE_EXPIRED"
LAX_PROBLEM = hc.Problem(LAX, "2026-12-08T18", SED, datetime(2026, 12, 9, 3, 52, 1, tzinfo=UTC), 1, False)


def test_open_problems_reads_the_live_index(control):
    assert hc.open_problems(control) == [LAX_PROBLEM]
    control.update_item(Key={"PK": f"PIPELINE#{LAX}", "SK": f"PROBLEM#2026-12-08T18#{SED}"},
                        UpdateExpression="SET stoppedAt = :s", ExpressionAttributeValues={":s": "2026-12-09T09:00:00Z"})
    assert [p.stopped for p in hc.open_problems(control)] == [True]


def test_live_configs_lists_the_config_rows_on_the_live_index(control):
    control.put_item(Item={"PK": "PIPELINE#banking-close-lax", "SK": "OTHER", "live": "CONFIG"})
    assert hc.live_configs(control) == sorted(pipeline_ids())


def test_reads_never_scan(control):
    calls = []
    control.meta.client.meta.events.register("before-call.dynamodb", lambda model, **kw: calls.append(model.name))
    hc.open_problems(control)
    hc.live_configs(control)
    assert calls == ["Query", "Query"]


def test_discover_keeps_only_the_bucket_and_control_table_names():
    client = boto3.client("lambda", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
    variables = {"S3_BUCKET": "data-bucket", "INTERLOCK_CONTROL_TABLE": "dev-interlock-control", "OTHER": "private"}
    request = {"FunctionName": "dev-cdr-rollup-hour"}
    with Stubber(client) as stub:
        stub.add_response("get_function_configuration", {"Environment": {"Variables": variables}}, request)
        assert discover(client, names("dev")) == ("data-bucket", "dev-interlock-control")
        stub.add_response("get_function_configuration", {"Environment": {"Variables": {"S3_BUCKET": "data-bucket"}}},
                          request)
        with pytest.raises(ValueError, match="INTERLOCK_CONTROL_TABLE") as e:
            discover(client, names("dev"))
        assert "data-bucket" not in str(e.value)
