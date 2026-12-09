"""HandleFailure task: the Catch target of every CaseAnalysis state.

Records the failure, marks the raw case folder with ``failed.json`` (so retrieval and cleanup
leave it alone while it waits for redrive) and sends the case to the failed-cases DLQ. Run
``scripts/redrive-dlq.sh <uniqueId> summary`` to retry it.
"""

import json
from typing import Any

from aws_lambda_powertools import Logger, Metrics, Tracer
from aws_lambda_powertools.metrics import MetricUnit
from aws_lambda_powertools.utilities.typing import LambdaContext

from common.env import require_env
from common.records import utc_now_iso
from common.s3 import FAILED_FILE, case_key, write_json
from common.sqs import send_message
from common.tasks import require_case_keys

logger = Logger()
tracer = Tracer()
metrics = Metrics()

MAX_CAUSE_CHARS = 2000


def describe_error(event: dict[str, Any]) -> dict[str, str]:
    """Return the Step Functions error name and a trimmed cause."""
    error = event.get("error") or {}
    cause = str(error.get("Cause", ""))
    try:
        parsed = json.loads(cause)
        if isinstance(parsed, dict):
            cause = str(parsed.get("errorMessage", cause))
    except (json.JSONDecodeError, TypeError):
        pass
    return {"error": str(error.get("Error", "Unknown")), "cause": cause[:MAX_CAUSE_CHARS]}


@logger.inject_lambda_context(log_event=False)
@tracer.capture_lambda_handler
@metrics.log_metrics(raise_on_empty_metrics=False)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    """Queue the failed case for redrive."""
    account_id, display_id = require_case_keys(event)
    failure = describe_error(event)
    failed_at = utc_now_iso()
    attempt = int(event.get("attempt", 1))
    write_json(
        require_env("RAW_BUCKET"),
        case_key(account_id, display_id, FAILED_FILE),
        {**failure, "failedAt": failed_at, "attempt": attempt, "runId": event.get("runId")},
    )
    send_message(
        require_env("FAILED_CASES_QUEUE_URL"),
        {
            "accountId": account_id,
            "caseId": event.get("caseId"),
            "displayId": display_id,
            "runId": event.get("runId") or "manual",
            "attempt": attempt + 1,
            "lastError": failure,
            "failedAt": failed_at,
        },
    )
    metrics.add_metric(name="CasesFailed", unit=MetricUnit.Count, value=1)
    logger.error(
        "Case analysis failed",
        extra={"accountId": account_id, "displayId": display_id, "attempt": attempt, **failure},
    )
    return {"status": "queued-for-redrive", **failure}
