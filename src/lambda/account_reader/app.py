"""Account Reader: fan out one SQS message per account from a new account-list file.

Triggered by an S3 ``Object Created`` event (delivered through EventBridge) on
``runs/<runId>/accounts.json``.
"""

import re
from typing import Any
from urllib.parse import unquote_plus

from aws_lambda_powertools import Logger, Metrics, Tracer
from aws_lambda_powertools.metrics import MetricUnit
from aws_lambda_powertools.utilities.typing import LambdaContext

from common.env import require_env
from common.errors import ValidationError
from common.s3 import read_json
from common.sqs import send_messages_batch

logger = Logger()
tracer = Tracer()
metrics = Metrics()

_ACCOUNT_ID = re.compile(r"^\d{12}$")


def extract_objects(event: dict[str, Any]) -> list[tuple[str, str]]:
    """Return ``(bucket, key)`` pairs from an EventBridge S3 event or an S3 notification event."""
    if "detail" in event:
        detail = event["detail"]
        return [(detail["bucket"]["name"], detail["object"]["key"])]
    return [
        (record["s3"]["bucket"]["name"], unquote_plus(record["s3"]["object"]["key"]))
        for record in event.get("Records", [])
    ]


def build_messages(document: dict[str, Any]) -> list[dict[str, str]]:
    """Validate the account list and return one queue message per account."""
    run_id = document.get("runId")
    if not isinstance(run_id, str) or not run_id:
        raise ValidationError("Account list has no runId")
    messages = []
    for account in document.get("accounts", []):
        account_id = str(account.get("accountId", ""))
        if not _ACCOUNT_ID.match(account_id):
            raise ValidationError(f"Invalid account ID in account list: {account_id!r}")
        messages.append({"accountId": account_id, "accountName": account.get("accountName", ""), "runId": run_id})
    return messages


@logger.inject_lambda_context(log_event=True)
@tracer.capture_lambda_handler
@metrics.log_metrics(raise_on_empty_metrics=False)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    """Queue every account in the new account list to the active-accounts queue."""
    queue_url = require_env("ACTIVE_ACCOUNTS_QUEUE_URL")
    queued = 0
    for bucket, key in extract_objects(event):
        if not key.endswith("accounts.json"):
            logger.info("Ignoring object", extra={"key": key})
            continue
        messages = build_messages(read_json(bucket, key))
        queued += send_messages_batch(queue_url, messages)
        logger.info("Accounts queued", extra={"key": key, "accounts": len(messages)})
    metrics.add_metric(name="AccountsQueued", unit=MetricUnit.Count, value=queued)
    # The heartbeat proves the scheduled run reached fan-out; a missing heartbeat raises an alarm.
    metrics.add_metric(name="DailyRunHeartbeat", unit=MetricUnit.Count, value=1)
    return {"queued": queued}
