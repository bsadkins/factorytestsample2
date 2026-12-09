"""RCAAnalysis task: Bedrock call 2, summary to one RCA category and reason."""

from typing import Any

from aws_lambda_powertools import Logger, Metrics, Tracer
from aws_lambda_powertools.utilities.typing import LambdaContext

from common.classification import RCA_SPEC, classify
from common.records import utc_now_iso
from common.tasks import require_summary

logger = Logger()
tracer = Tracer()
metrics = Metrics()


@logger.inject_lambda_context(log_event=False)
@tracer.capture_lambda_handler
@metrics.log_metrics(raise_on_empty_metrics=False)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    """Classify the case summary by root cause."""
    result = classify(require_summary(event), RCA_SPEC, metrics=metrics)
    logger.info(
        "RCA classified",
        extra={"displayId": event.get("displayId"), "category": result.category, "attempts": result.attempts},
    )
    return {"RCA_Category": result.category, "RCA_Reason": result.reason, "RCA_Retrieval_Date": utc_now_iso()}
