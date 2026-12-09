"""UpdateCaseMetadata task: merge raw metadata and Bedrock outputs into the processed bucket.

The processed ``data.json`` is written with a single ``PutObject`` as the last step of the
workflow, so a record is either complete or absent; there is never a half-written record.
"""

from typing import Any

from aws_lambda_powertools import Logger, Metrics, Tracer
from aws_lambda_powertools.metrics import MetricUnit
from aws_lambda_powertools.utilities.typing import LambdaContext

from common.env import require_env
from common.errors import ValidationError
from common.records import build_processed_record
from common.s3 import DATA_FILE, case_key, read_json, write_json
from common.tasks import require_case_keys

logger = Logger()
tracer = Tracer()
metrics = Metrics()


def _section(event: dict[str, Any], name: str, *keys: str) -> dict[str, Any]:
    section = event.get(name)
    if not isinstance(section, dict) or any(key not in section for key in keys):
        raise ValidationError(f"Task input is missing {name} fields {keys}")
    return section


@logger.inject_lambda_context(log_event=False)
@tracer.capture_lambda_handler
@metrics.log_metrics(raise_on_empty_metrics=False)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    """Write the enriched record to ``account_number=<id>/case_number=<displayId>/data.json``."""
    account_id, display_id = require_case_keys(event)
    summary = _section(event, "summary", "Case_Summary", "Model_Id", "Prompt_Version")
    rca = _section(event, "rca", "RCA_Category", "RCA_Reason", "RCA_Retrieval_Date")
    lifecycle = _section(event, "lifecycle", "Lifecycle_Category", "Lifecycle_Reason", "Lifecycle_Retrieval_Date")
    key = case_key(account_id, display_id, DATA_FILE)
    raw = read_json(require_env("RAW_BUCKET"), key)
    record = build_processed_record(
        raw,
        summary=summary["Case_Summary"],
        rca_category=rca["RCA_Category"],
        rca_reason=rca["RCA_Reason"],
        rca_date=rca["RCA_Retrieval_Date"],
        lifecycle_category=lifecycle["Lifecycle_Category"],
        lifecycle_reason=lifecycle["Lifecycle_Reason"],
        lifecycle_date=lifecycle["Lifecycle_Retrieval_Date"],
        model_id=summary["Model_Id"],
        prompt_version=summary["Prompt_Version"],
    )
    write_json(require_env("PROCESSED_BUCKET"), key, record)
    metrics.add_metric(name="CasesProcessed", unit=MetricUnit.Count, value=1)
    logger.info(
        "Case processed",
        extra={
            "accountId": account_id,
            "displayId": display_id,
            "rcaCategory": record["RCA_Category"],
            "lifecycleCategory": record["Lifecycle_Category"],
        },
    )
    return {"processedKey": key}
