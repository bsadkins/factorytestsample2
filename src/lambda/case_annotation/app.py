"""Case Annotation: store the full case conversation and queue the case for analysis.

Triggered by the annotation queue. One message per case.
"""

import re
from typing import Any

from aws_lambda_powertools import Logger, Metrics, Tracer
from aws_lambda_powertools.metrics import MetricUnit
from aws_lambda_powertools.utilities.data_classes.sqs_event import SQSRecord
from aws_lambda_powertools.utilities.typing import LambdaContext

from common.aws import assume_role, retry_with_backoff
from common.env import require_env
from common.errors import ValidationError
from common.idempotency import process_sqs_batch
from common.records import build_annotation
from common.s3 import ANNOTATION_FILE, case_key, write_json
from common.sqs import send_message

logger = Logger()
tracer = Tracer()
metrics = Metrics()

_ACCOUNT_ID = re.compile(r"^\d{12}$")
_DISPLAY_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def parse_case_message(body: Any) -> dict[str, str]:
    """Validate an annotation queue message."""
    if not isinstance(body, dict):
        raise ValidationError(f"Invalid case message: {body!r}")
    account_id = str(body.get("accountId", ""))
    display_id = str(body.get("displayId", ""))
    case_id = str(body.get("caseId", ""))
    if not _ACCOUNT_ID.match(account_id) or not _DISPLAY_ID.match(display_id) or not case_id:
        raise ValidationError(f"Invalid case message: {body!r}")
    return {
        "accountId": account_id,
        "accountName": str(body.get("accountName", "")),
        "caseId": case_id,
        "displayId": display_id,
        "runId": str(body.get("runId") or "manual"),
    }


@retry_with_backoff(max_attempts=5)
def fetch_communications(support: Any, case_id: str) -> list[dict[str, Any]]:
    """Page through ``DescribeCommunications`` for one case."""
    communications: list[dict[str, Any]] = []
    for page in support.get_paginator("describe_communications").paginate(
        caseId=case_id, PaginationConfig={"PageSize": 100}
    ):
        communications.extend(page.get("communications", []))
    return communications


@tracer.capture_method
def process_case(message: dict[str, str]) -> dict[str, Any]:
    """Fetch, store and forward one case conversation."""
    session = assume_role(
        message["accountId"], require_env("MEMBER_ROLE_NAME"), f"case-annotation-{message['accountId']}"
    )
    support = session.client("support", region_name=require_env("SUPPORT_API_REGION"))
    communications = fetch_communications(support, message["caseId"])
    write_json(
        require_env("RAW_BUCKET"),
        case_key(message["accountId"], message["displayId"], ANNOTATION_FILE),
        build_annotation(message["caseId"], communications),
    )
    send_message(
        require_env("SUMMARY_QUEUE_URL"),
        {
            "accountId": message["accountId"],
            "caseId": message["caseId"],
            "displayId": message["displayId"],
            "runId": message["runId"],
            "attempt": 1,
        },
    )
    metrics.add_metric(name="CasesAnnotated", unit=MetricUnit.Count, value=1)
    logger.info(
        "Case annotated",
        extra={
            "accountId": message["accountId"],
            "displayId": message["displayId"],
            "communications": len(communications),
        },
    )
    return {"displayId": message["displayId"], "communications": len(communications)}


def record_handler(record: SQSRecord) -> dict[str, Any]:
    """Process one annotation queue message."""
    return process_case(parse_case_message(record.json_body))


@logger.inject_lambda_context(log_event=False)
@tracer.capture_lambda_handler
@metrics.log_metrics(raise_on_empty_metrics=False)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    """SQS entry point with partial batch failure reporting."""
    return process_sqs_batch(event, context, record_handler)
