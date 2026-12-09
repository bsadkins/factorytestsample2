"""Account Lookup: list ACTIVE member accounts in the Organization and write them to S3.

Triggered daily by EventBridge Scheduler, or by hand with ``aws lambda invoke``.
"""

from datetime import UTC, datetime
from typing import Any

from aws_lambda_powertools import Logger, Metrics, Tracer
from aws_lambda_powertools.metrics import MetricUnit
from aws_lambda_powertools.utilities.typing import LambdaContext

from common.aws import get_client, retry_with_backoff
from common.env import require_env
from common.s3 import write_json

logger = Logger()
tracer = Tracer()
metrics = Metrics()


def make_run_id(now: datetime) -> str:
    """Return a run ID such as ``20261209T000000Z``; it becomes part of execution names."""
    return now.strftime("%Y%m%dT%H%M%SZ")


@retry_with_backoff(max_attempts=5)
def _list_pages(org_client: Any) -> list[dict[str, Any]]:
    accounts: list[dict[str, Any]] = []
    for page in org_client.get_paginator("list_accounts").paginate():
        accounts.extend(page.get("Accounts", []))
    return accounts


@tracer.capture_method
def list_active_accounts(org_client: Any, management_account_id: str) -> tuple[list[dict[str, str]], dict[str, int]]:
    """Return ACTIVE member accounts (excluding the management account) and exclusion counts."""
    active: list[dict[str, str]] = []
    excluded = {"management": 0, "notActive": 0}
    for account in _list_pages(org_client):
        # Organizations is replacing ``Status`` with ``State``; accept either.
        state = account.get("State") or account.get("Status")
        if account["Id"] == management_account_id:
            excluded["management"] += 1
        elif state != "ACTIVE":
            excluded["notActive"] += 1
        else:
            active.append({"accountId": account["Id"], "accountName": account.get("Name", "")})
    active.sort(key=lambda item: item["accountId"])
    return active, excluded


@logger.inject_lambda_context(log_event=False)
@tracer.capture_lambda_handler
@metrics.log_metrics(raise_on_empty_metrics=False)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    """Write ``runs/<runId>/accounts.json`` to the account-list bucket."""
    bucket = require_env("ACCOUNT_LIST_BUCKET")
    management_account_id = require_env("MANAGEMENT_ACCOUNT_ID")
    accounts, excluded = list_active_accounts(get_client("organizations"), management_account_id)
    now = datetime.now(UTC)
    run_id = make_run_id(now)
    key = f"runs/{run_id}/accounts.json"
    write_json(
        bucket,
        key,
        {
            "runId": run_id,
            "generatedAt": now.isoformat(timespec="seconds"),
            "accountCount": len(accounts),
            "excluded": excluded,
            "accounts": accounts,
        },
    )
    metrics.add_metric(name="AccountsDiscovered", unit=MetricUnit.Count, value=len(accounts))
    metrics.add_metric(name="AccountsExcluded", unit=MetricUnit.Count, value=sum(excluded.values()))
    logger.info("Account list written", extra={"runId": run_id, "key": key, "accounts": len(accounts), **excluded})
    return {"runId": run_id, "key": key, "accountCount": len(accounts), "excluded": excluded}
