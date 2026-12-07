"""Feed consumer: S3 notifies one SQS queue of each landing file, and this
Lambda writes the file's interlock sensor row (sensor.py). A failed message
goes back in batchItemFailures, so SQS retries only it, then its DLQ.
"""
import json
import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime
from functools import cache
from urllib.parse import unquote_plus

import boto3

from bronze_consumer.sensor import NotPassingYet, check_body, route, write

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


@cache
def _clients():
    return boto3.client("s3"), boto3.resource("dynamodb").Table(os.environ["INTERLOCK_CONTROL_TABLE"])


def lambda_handler(event: dict, context: object) -> dict:
    s3, table = _clients()
    return handle(event, s3, table, lambda: datetime.now(UTC))


def handle(event: dict, s3, table, clock: Callable[[], datetime]) -> dict:
    failures = []
    for message in event["Records"]:
        try:
            # S3's test event, sent when the notification is set up, has no Records.
            for record in json.loads(message["body"]).get("Records", []):
                _consume(record, s3, table, clock)
        except NotPassingYet as err:  # expected while a straggler beats its complete file
            logger.warning("message %s: %s; SQS delivers it again", message["messageId"], err)
            failures.append({"itemIdentifier": message["messageId"]})
        except Exception:
            logger.exception("message %s failed; SQS delivers it again", message["messageId"])
            failures.append({"itemIdentifier": message["messageId"]})
    return {"batchItemFailures": failures}


def _consume(record: dict, s3, table, clock: Callable[[], datetime]) -> None:
    key = unquote_plus(record["s3"]["object"]["key"])  # S3 sends keys URL-encoded
    row = route(key)
    body = json.loads(s3.get_object(Bucket=record["s3"]["bucket"]["name"], Key=key)["Body"].read())
    check_body(row, body)
    wrote = write(table, row, body, datetime.fromisoformat(record["eventTime"]), clock())
    logger.info("%s: %s %s", key, "wrote" if wrote else "already written, skipped", row.sensor)
