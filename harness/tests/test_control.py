"""Stack discovery."""
import boto3
import pytest
from botocore.stub import Stubber

from harness.stack import discover, names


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
