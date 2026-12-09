"""Case Cleanup: remove raw case folders that never reached the processed bucket.

Runs daily. A folder is stale when it has no processed record and its newest object is older
than ``STALE_AFTER_HOURS``. Folders marked ``failed.json`` are kept for
``FAILED_RETENTION_DAYS`` so they can be redriven from the DLQ first. Removing a stale folder
lets the next scheduled run retrieve and process the case again.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from aws_lambda_powertools import Logger, Metrics, Tracer
from aws_lambda_powertools.metrics import MetricUnit
from aws_lambda_powertools.utilities.typing import LambdaContext

from common.env import int_env, require_env
from common.s3 import CASE_KEY_PATTERN, FAILED_FILE, delete_keys, iter_objects, list_case_numbers

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

logger = Logger()
tracer = Tracer()
metrics = Metrics()


@dataclass
class CaseFolder:
    """Objects found under one raw case folder."""

    account_id: str
    display_id: str
    keys: list[str] = field(default_factory=list)
    newest: datetime = EPOCH
    failed: bool = False


def scan_raw_bucket(bucket: str) -> dict[tuple[str, str], CaseFolder]:
    """Group every raw object by ``(accountId, displayId)``."""
    folders: dict[tuple[str, str], CaseFolder] = {}
    for item in iter_objects(bucket):
        match = CASE_KEY_PATTERN.match(item["Key"])
        if not match:
            continue
        key = (match["account"], match["case"])
        folder = folders.setdefault(key, CaseFolder(match["account"], match["case"]))
        folder.keys.append(item["Key"])
        folder.newest = max(folder.newest, item["LastModified"])
        folder.failed = folder.failed or match["file"] == FAILED_FILE
    return folders


def find_stale(
    folders: dict[tuple[str, str], CaseFolder],
    processed: dict[str, set[str]],
    now: datetime,
    stale_after: timedelta,
    failed_retention: timedelta,
) -> list[CaseFolder]:
    """Return folders with no processed record that are older than their retention window."""
    stale = []
    for (account_id, display_id), folder in folders.items():
        if display_id in processed.get(account_id, set()):
            continue
        age = now - folder.newest
        if age > (failed_retention if folder.failed else stale_after):
            stale.append(folder)
    return stale


@logger.inject_lambda_context(log_event=False)
@tracer.capture_lambda_handler
@metrics.log_metrics(raise_on_empty_metrics=False)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    """Delete stale raw folders and publish cleanup counts."""
    raw_bucket = require_env("RAW_BUCKET")
    processed_bucket = require_env("PROCESSED_BUCKET")
    stale_after = timedelta(hours=int_env("STALE_AFTER_HOURS", 12, minimum=1))
    failed_retention = timedelta(days=int_env("FAILED_RETENTION_DAYS", 14, minimum=1))

    folders = scan_raw_bucket(raw_bucket)
    accounts = {account_id for account_id, _ in folders}
    processed = {account_id: list_case_numbers(processed_bucket, account_id) for account_id in accounts}
    stale = find_stale(folders, processed, datetime.now(UTC), stale_after, failed_retention)

    deleted = 0
    errors = 0
    for folder in stale:
        try:
            failed_keys = delete_keys(raw_bucket, folder.keys)
        except Exception:
            logger.exception("Cleanup failed", extra={"accountId": folder.account_id, "displayId": folder.display_id})
            errors += 1
            continue
        if failed_keys:
            errors += 1
            logger.error("Some objects were not deleted", extra={"keys": failed_keys})
        else:
            deleted += 1

    metrics.add_metric(name="StaleCasesFound", unit=MetricUnit.Count, value=len(stale))
    metrics.add_metric(name="StaleCasesDeleted", unit=MetricUnit.Count, value=deleted)
    metrics.add_metric(name="CleanupErrors", unit=MetricUnit.Count, value=errors)
    result = {"scanned": len(folders), "stale": len(stale), "deleted": deleted, "errors": errors}
    logger.info("Cleanup complete", extra=result)
    return result
