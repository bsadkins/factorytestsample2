from datetime import UTC, datetime, timedelta

import pytest
from case_cleanup import app

from common.s3 import case_key

ACCOUNT = "222222222222"
OTHER = "333333333333"
RAW = "test-case-raw"
PROCESSED = "test-case-processed"


def shift_clock(monkeypatch, delta: timedelta) -> None:
    """Make the handler see ``now + delta`` so objects written by moto look old."""

    class ShiftedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + delta

    monkeypatch.setattr(app, "datetime", ShiftedDatetime)


@pytest.fixture
def raw_layout(resources):
    # Processed: kept even though old.
    resources.put_json(RAW, case_key(ACCOUNT, "1"), {})
    resources.put_json(RAW, case_key(ACCOUNT, "1", "annotation.json"), {})
    resources.put_json(PROCESSED, case_key(ACCOUNT, "1"), {})
    # Never processed: stale.
    resources.put_json(RAW, case_key(ACCOUNT, "2"), {})
    resources.put_json(RAW, case_key(ACCOUNT, "2", "annotation.json"), {})
    resources.put_json(RAW, case_key(OTHER, "3"), {})
    # Failed and waiting for redrive.
    resources.put_json(RAW, case_key(ACCOUNT, "4"), {})
    resources.put_json(RAW, case_key(ACCOUNT, "4", "failed.json"), {})
    # Not part of the case layout.
    resources.put_json(RAW, "unrelated/readme.json", {})
    return resources


def test_find_stale_rules():
    now = datetime(2026, 1, 10, tzinfo=UTC)
    folders = {
        (ACCOUNT, "old"): app.CaseFolder(ACCOUNT, "old", ["k1"], now - timedelta(hours=13)),
        (ACCOUNT, "new"): app.CaseFolder(ACCOUNT, "new", ["k2"], now - timedelta(hours=1)),
        (ACCOUNT, "done"): app.CaseFolder(ACCOUNT, "done", ["k3"], now - timedelta(days=30)),
        (ACCOUNT, "failed"): app.CaseFolder(ACCOUNT, "failed", ["k4"], now - timedelta(days=3), failed=True),
        (OTHER, "failed-old"): app.CaseFolder(OTHER, "failed-old", ["k5"], now - timedelta(days=15), failed=True),
    }
    stale = app.find_stale(folders, {ACCOUNT: {"done"}}, now, timedelta(hours=12), timedelta(days=14))
    assert sorted(folder.display_id for folder in stale) == ["failed-old", "old"]


def test_scan_raw_bucket_groups_objects(raw_layout):
    folders = app.scan_raw_bucket(RAW)
    assert set(folders) == {(ACCOUNT, "1"), (ACCOUNT, "2"), (OTHER, "3"), (ACCOUNT, "4")}
    assert len(folders[(ACCOUNT, "2")].keys) == 2
    assert folders[(ACCOUNT, "4")].failed is True
    assert folders[(ACCOUNT, "2")].failed is False
    assert folders[(ACCOUNT, "2")].newest > app.EPOCH


def test_recent_folders_are_left_alone(raw_layout, lambda_context, emitted_metrics):
    result = app.handler({}, lambda_context)
    assert result == {"scanned": 4, "stale": 0, "deleted": 0, "errors": 0}
    assert emitted_metrics() == {"StaleCasesFound": 0, "StaleCasesDeleted": 0, "CleanupErrors": 0}


def test_stale_unprocessed_folders_are_removed(raw_layout, lambda_context, emitted_metrics, monkeypatch):
    shift_clock(monkeypatch, timedelta(days=1))

    result = app.handler({}, lambda_context)

    assert result == {"scanned": 4, "stale": 2, "deleted": 2, "errors": 0}
    assert raw_layout.keys(RAW) == sorted(
        [
            case_key(ACCOUNT, "1"),
            case_key(ACCOUNT, "1", "annotation.json"),
            case_key(ACCOUNT, "4"),
            case_key(ACCOUNT, "4", "failed.json"),
            "unrelated/readme.json",
        ]
    )
    assert raw_layout.keys(PROCESSED) == [case_key(ACCOUNT, "1")]
    assert emitted_metrics() == {"StaleCasesFound": 2, "StaleCasesDeleted": 2, "CleanupErrors": 0}


def test_failed_folders_are_removed_after_retention(raw_layout, lambda_context, monkeypatch):
    monkeypatch.setenv("FAILED_RETENTION_DAYS", "2")
    monkeypatch.setenv("STALE_AFTER_HOURS", "24")
    shift_clock(monkeypatch, timedelta(days=3))
    result = app.handler({}, lambda_context)
    assert result["deleted"] == 3
    assert raw_layout.keys(RAW, f"account_number={ACCOUNT}/case_number=4/") == []


def test_delete_failures_are_counted(raw_layout, lambda_context, emitted_metrics, monkeypatch):
    shift_clock(monkeypatch, timedelta(days=1))
    outcomes = iter([RuntimeError("S3 down"), ["account_number=x/key"]])

    def flaky_delete(bucket, keys):
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(app, "delete_keys", flaky_delete)
    result = app.handler({}, lambda_context)
    assert result == {"scanned": 4, "stale": 2, "deleted": 0, "errors": 2}
    assert emitted_metrics()["CleanupErrors"] == 2


def test_empty_bucket(resources, lambda_context):
    assert app.handler({}, lambda_context) == {"scanned": 0, "stale": 0, "deleted": 0, "errors": 0}
