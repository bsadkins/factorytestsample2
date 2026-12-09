"""Case Retrieval: read resolved cases for one member account and queue new ones for annotation.

Triggered by the active-accounts queue. One message per account.
"""

import calendar
import re
from datetime import UTC, datetime
from typing import Any

from aws_lambda_powertools import Logger, Metrics, Tracer
from aws_lambda_powertools.metrics import MetricUnit
from aws_lambda_powertools.utilities.data_classes.sqs_event import SQSRecord
from aws_lambda_powertools.utilities.typing import LambdaContext
from botocore.exceptions import ClientError

from common.aws import assume_role, error_code, retry_with_backoff
from common.env import int_env, require_env
from common.errors import MemberRoleUnavailableError, SupportPlanRequiredError, ValidationError
from common.idempotency import process_sqs_batch
from common.records import build_raw_case
from common.s3 import DATA_FILE, case_key, delete_keys, list_case_numbers, write_json
from common.sqs import send_message

logger = Logger()
tracer = Tracer()
metrics = Metrics()

_ACCOUNT_ID = re.compile(r"^\d{12}$")


def subtract_months(moment: datetime, months: int) -> datetime:
    """Return ``moment`` minus ``months`` calendar months, clamping the day to the month length."""
    month_index = moment.month - 1 - months
    year = moment.year + month_index // 12
    month = month_index % 12 + 1
    day = min(moment.day, calendar.monthrange(year, month)[1])
    return moment.replace(year=year, month=month, day=day)


def parse_account_message(body: Any) -> dict[str, str]:
    """Validate an active-accounts queue message."""
    if not isinstance(body, dict) or not _ACCOUNT_ID.match(str(body.get("accountId", ""))):
        raise ValidationError(f"Invalid account message: {body!r}")
    return {
        "accountId": str(body["accountId"]),
        "accountName": str(body.get("accountName", "")),
        "runId": str(body.get("runId") or "manual"),
    }


@retry_with_backoff(max_attempts=5)
def fetch_resolved_cases(support: Any, after_time: datetime) -> list[dict[str, Any]]:
    """Page through ``DescribeCases`` and return resolved cases created after ``after_time``.

    Raises:
        SupportPlanRequiredError: the account lacks Business or Enterprise Support.
        MemberRoleUnavailableError: the member role exists but may not call the Support API.
    """
    cases: list[dict[str, Any]] = []
    try:
        paginator = support.get_paginator("describe_cases")
        for page in paginator.paginate(
            afterTime=after_time.isoformat(),
            includeResolvedCases=True,
            includeCommunications=False,
            language="en",
            PaginationConfig={"PageSize": 100},
        ):
            cases.extend(page.get("cases", []))
    except ClientError as exc:
        code = error_code(exc)
        if code == "SubscriptionRequiredException":
            raise SupportPlanRequiredError(str(exc)) from exc
        if code in {"AccessDeniedException", "AccessDenied"}:
            raise MemberRoleUnavailableError(str(exc)) from exc
        raise
    return [case for case in cases if case.get("status") == "resolved"]


def _skip(account_id: str, reason: str, detail: str) -> dict[str, Any]:
    metrics.add_metric(name="AccountsSkipped", unit=MetricUnit.Count, value=1)
    metric = "AccountsSkippedNoSupportPlan" if reason == "no-support-plan" else "AccountsSkippedNoRole"
    metrics.add_metric(name=metric, unit=MetricUnit.Count, value=1)
    logger.warning("Account skipped", extra={"accountId": account_id, "reason": reason, "detail": detail})
    return {"accountId": account_id, "status": "skipped", "reason": reason}


@tracer.capture_method
def process_account(message: dict[str, str]) -> dict[str, Any]:
    """Retrieve, de-duplicate, store and queue the resolved cases of one account."""
    account_id = message["accountId"]
    raw_bucket = require_env("RAW_BUCKET")
    processed_bucket = require_env("PROCESSED_BUCKET")
    queue_url = require_env("ANNOTATION_QUEUE_URL")
    lookback = int_env("LOOKBACK_MONTHS", 12, minimum=1, maximum=12)

    try:
        session = assume_role(account_id, require_env("MEMBER_ROLE_NAME"), f"case-retrieval-{account_id}")
        support = session.client("support", region_name=require_env("SUPPORT_API_REGION"))
        cases = fetch_resolved_cases(support, subtract_months(datetime.now(UTC), lookback))
    except MemberRoleUnavailableError as exc:
        return _skip(account_id, "no-role", str(exc))
    except SupportPlanRequiredError as exc:
        return _skip(account_id, "no-support-plan", str(exc))

    processed = list_case_numbers(processed_bucket, account_id)
    in_flight = list_case_numbers(raw_bucket, account_id) - processed
    new_cases = [case for case in cases if str(case.get("displayId")) not in processed | in_flight]

    for case in new_cases:
        display_id = str(case["displayId"])
        raw_key = case_key(account_id, display_id, DATA_FILE)
        write_json(raw_bucket, raw_key, build_raw_case(case, account_id, message["accountName"], message["runId"]))
        try:
            send_message(
                queue_url,
                {
                    "accountId": account_id,
                    "accountName": message["accountName"],
                    "caseId": case["caseId"],
                    "displayId": display_id,
                    "runId": message["runId"],
                },
            )
        except Exception:
            # Remove the in-flight marker so the retry (or the next run) picks the case up again.
            delete_keys(raw_bucket, [raw_key])
            raise

    already_processed = sum(1 for case in cases if str(case.get("displayId")) in processed)
    metrics.add_metric(name="CasesRetrieved", unit=MetricUnit.Count, value=len(new_cases))
    metrics.add_metric(name="CasesAlreadyProcessed", unit=MetricUnit.Count, value=already_processed)
    logger.info(
        "Account processed",
        extra={
            "accountId": account_id,
            "resolvedCases": len(cases),
            "newCases": len(new_cases),
            "alreadyProcessed": already_processed,
            "inFlight": len(cases) - len(new_cases) - already_processed,
        },
    )
    return {"accountId": account_id, "status": "ok", "newCases": len(new_cases)}


def record_handler(record: SQSRecord) -> dict[str, Any]:
    """Process one active-accounts message."""
    return process_account(parse_account_message(record.json_body))


@logger.inject_lambda_context(log_event=False)
@tracer.capture_lambda_handler
@metrics.log_metrics(raise_on_empty_metrics=False)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    """SQS entry point with partial batch failure reporting."""
    return process_sqs_batch(event, context, record_handler)
