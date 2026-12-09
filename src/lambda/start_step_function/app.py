"""Start Step Function: start one CaseAnalysis execution per case.

Triggered by the summary queue with limited concurrency. The execution name is derived from the
case, run and attempt, so a duplicate message cannot start a second execution.
"""

import json
import re
from typing import Any

from aws_lambda_powertools import Logger, Metrics, Tracer
from aws_lambda_powertools.metrics import MetricUnit
from aws_lambda_powertools.utilities.data_classes.sqs_event import SQSRecord
from aws_lambda_powertools.utilities.typing import LambdaContext
from botocore.exceptions import ClientError

from common.aws import error_code, get_client
from common.env import require_env
from common.errors import ValidationError
from common.idempotency import process_sqs_batch

logger = Logger()
tracer = Tracer()
metrics = Metrics()

_INVALID_NAME_CHARS = re.compile(r"[^A-Za-z0-9_-]")
_ACCOUNT_ID = re.compile(r"^\d{12}$")


def parse_summary_message(body: Any) -> dict[str, Any]:
    """Validate a summary queue (or redriven DLQ) message and return the execution input."""
    if not isinstance(body, dict):
        raise ValidationError(f"Invalid summary message: {body!r}")
    account_id = str(body.get("accountId", ""))
    if not _ACCOUNT_ID.match(account_id) or not body.get("caseId") or not body.get("displayId"):
        raise ValidationError(f"Invalid summary message: {body!r}")
    attempt = int(body.get("attempt", 1))
    if attempt < 1:
        raise ValidationError("attempt must be >= 1")
    return {
        "accountId": account_id,
        "caseId": str(body["caseId"]),
        "displayId": str(body["displayId"]),
        "runId": str(body.get("runId") or "manual"),
        "attempt": attempt,
    }


def execution_name(message: dict[str, Any]) -> str:
    """Return a deterministic execution name (at most 80 characters, ``[A-Za-z0-9_-]``)."""
    raw = f"{message['accountId']}-{message['displayId']}-{message['runId']}-a{message['attempt']}"
    return _INVALID_NAME_CHARS.sub("-", raw)[:80]


@tracer.capture_method
def start_execution(message: dict[str, Any]) -> dict[str, Any]:
    """Start the execution, treating ``ExecutionAlreadyExists`` as a duplicate rather than an error."""
    name = execution_name(message)
    try:
        response = get_client("stepfunctions").start_execution(
            stateMachineArn=require_env("STATE_MACHINE_ARN"), name=name, input=json.dumps(message)
        )
    except ClientError as exc:
        if error_code(exc) == "ExecutionAlreadyExists":
            metrics.add_metric(name="DuplicateExecutions", unit=MetricUnit.Count, value=1)
            logger.info("Duplicate execution ignored", extra={"executionName": name})
            return {"executionName": name, "status": "duplicate"}
        raise
    metrics.add_metric(name="ExecutionsStarted", unit=MetricUnit.Count, value=1)
    logger.info("Execution started", extra={"executionName": name, "executionArn": response["executionArn"]})
    return {"executionName": name, "status": "started"}


def record_handler(record: SQSRecord) -> dict[str, Any]:
    """Process one summary queue message."""
    return start_execution(parse_summary_message(record.json_body))


@logger.inject_lambda_context(log_event=False)
@tracer.capture_lambda_handler
@metrics.log_metrics(raise_on_empty_metrics=False)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    """SQS entry point with partial batch failure reporting."""
    return process_sqs_batch(event, context, record_handler)
