"""CaseSummary task: Bedrock call 1, annotation to a 600-650 character summary."""

from typing import Any

from aws_lambda_powertools import Logger, Metrics, Tracer
from aws_lambda_powertools.utilities.typing import LambdaContext

from common.env import require_env
from common.records import utc_now_iso
from common.s3 import ANNOTATION_FILE, case_key, read_json
from common.summary import generate_summary
from common.tasks import require_case_keys
from common.templates import prompt_version

logger = Logger()
tracer = Tracer()
metrics = Metrics()


@logger.inject_lambda_context(log_event=False)
@tracer.capture_lambda_handler
@metrics.log_metrics(raise_on_empty_metrics=False)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    """Summarise the stored conversation of one case."""
    account_id, display_id = require_case_keys(event)
    annotation = read_json(require_env("RAW_BUCKET"), case_key(account_id, display_id, ANNOTATION_FILE))
    result = generate_summary(str(annotation.get("annotationText", "")), metrics=metrics)
    logger.info(
        "Summary generated",
        extra={
            "accountId": account_id,
            "displayId": display_id,
            "length": len(result.text),
            "attempts": result.attempts,
            "withinRange": result.within_range,
        },
    )
    return {
        "Case_Summary": result.text,
        "Summary_Retrieval_Date": utc_now_iso(),
        "Summary_Attempts": result.attempts,
        "Model_Id": result.model_id,
        "Prompt_Version": prompt_version(),
    }
