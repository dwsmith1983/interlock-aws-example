import logging
import re

from bronze_consumer.s3_reader import read_jsonl_gz
from bronze_consumer.sensor import update_hourly_sensor

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

_PARTITION_RE = re.compile(r"par_day=(\d{8})/par_hour=(\d{2})")


def lambda_handler(event: dict, context) -> dict:
    """Count the records in a new raw CDR file (an S3 Object Created event) and update the hourly sensor."""
    bucket = event["detail"]["bucket"]["name"]
    key = event["detail"]["object"]["key"]

    if not key.startswith("cdr/") or not key.endswith(".jsonl.gz"):
        logger.info("Skipping %s", key)
        return {"processed": 0}

    # Extract par_day/par_hour from S3 key (authoritative source)
    m = _PARTITION_RE.search(key)
    if not m:
        logger.warning("Cannot extract partition from key: %s", key)
        return {"processed": 0}
    par_day, par_hour = m.group(1), m.group(2)

    records = read_jsonl_gz(bucket, key)
    if not records:
        logger.info("No records in %s", key)
        return {"processed": 0}
    logger.info("Read %d records from s3://%s/%s", len(records), bucket, key)
    update_hourly_sensor("cdr", par_day, par_hour, len(records))
    return {"processed": 1}
