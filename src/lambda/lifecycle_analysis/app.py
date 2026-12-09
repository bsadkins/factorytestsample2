"""LifecycleAnalysis task: Bedrock call 3, summary to one resilience-lifecycle category and reason."""

from typing import Any

from aws_lambda_powertools import Logger, Metrics, Tracer
from aws_lambda_powertools.utilities.typing import LambdaContext

from common.classification import LIFECYCLE_SPEC, classify
from common.records import utc_now_iso
from common.tasks import require_summary

logger = Logger()
tracer = Tracer()
metrics = Metrics()


@logger.inject_lambda_context(log_event=False)
@tracer.capture_lambda_handler
@metrics.log_metrics(raise_on_empty_metrics=False)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    """Classify the case summary by the resilience practice that would have prevented it."""
    result = classify(require_summary(event), LIFECYCLE_SPEC, metrics=metrics)
    logger.info(
        "Lifecycle classified",
        extra={"displayId": event.get("displayId"), "category": result.category, "attempts": result.attempts},
    )
    return {
        "Lifecycle_Category": result.category,
        "Lifecycle_Reason": result.reason,
        "Lifecycle_Retrieval_Date": utc_now_iso(),
    }
