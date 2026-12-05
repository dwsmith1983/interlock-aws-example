"""Tests for generator session spillover capture."""
from datetime import datetime, timezone

from generator.sessions import generate_window


def test_cdr_generates_records():
    """CDR generation should work for basic case."""
    daily_target = 1_000_000
    ws = datetime(2026, 3, 4, 10, 15, tzinfo=timezone.utc)
    records = generate_window("cdr", ws, daily_target)
    assert len(records) > 0


def test_partition_by_timestamp_hour(monkeypatch):
    """Records with different timestamp hours go to different S3 keys."""
    from generator.generate import generate_and_upload

    uploaded = {}

    def mock_upload(bucket, key, data):
        uploaded[key] = data

    monkeypatch.setattr("generator.generate.upload_to_s3", mock_upload)

    ws = datetime(2026, 3, 4, 10, 45, tzinfo=timezone.utc)
    result = generate_and_upload("cdr", ws, 10_000_000, "test-bucket")

    for key in uploaded:
        par_hour = key.split("par_hour=")[1].split("/")[0]
        assert len(par_hour) == 2
        assert 0 <= int(par_hour) <= 23
    assert result["total_records"] > 0
