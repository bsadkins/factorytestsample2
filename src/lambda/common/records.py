"""Case record construction for the raw and processed buckets."""

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROCESSED_FIELDS: tuple[str, ...] = tuple(
    json.loads((Path(__file__).parent / "processed_record_fields.json").read_text(encoding="utf-8"))["fields"]
)

RAW_CASE_FIELDS = (
    "caseId",
    "displayId",
    "subject",
    "serviceCode",
    "categoryCode",
    "severityCode",
    "submittedBy",
    "timeCreated",
    "status",
)


def utc_now_iso() -> str:
    """Return the current UTC time as an ISO 8601 string with a ``Z`` suffix."""
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def build_raw_case(case: Mapping[str, Any], account_id: str, account_name: str, run_id: str) -> dict[str, Any]:
    """Return the raw ``data.json`` content for one case returned by ``DescribeCases``."""
    record: dict[str, Any] = {field: case.get(field) for field in RAW_CASE_FIELDS}
    record.update(
        {
            "accountId": account_id,
            "accountName": account_name,
            "runId": run_id,
            "Case_Retrieval_Date": utc_now_iso(),
        }
    )
    return record


def build_annotation(case_id: str, communications: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Return the raw ``annotation.json`` content: the full conversation, oldest first."""
    ordered = sorted(communications, key=lambda item: str(item.get("timeCreated", "")))
    lines = [
        f"[{item.get('timeCreated', '')}] {item.get('submittedBy', 'unknown')}:\n{item.get('body', '').strip()}"
        for item in ordered
    ]
    return {
        "caseId": case_id,
        "communicationCount": len(ordered),
        "communications": [{key: item.get(key) for key in ("timeCreated", "submittedBy", "body")} for item in ordered],
        "annotationText": "\n\n".join(lines),
        "retrievedAt": utc_now_iso(),
    }


def build_processed_record(
    raw: Mapping[str, Any],
    *,
    summary: str,
    rca_category: str,
    rca_reason: str,
    rca_date: str,
    lifecycle_category: str,
    lifecycle_reason: str,
    lifecycle_date: str,
    model_id: str,
    prompt_version: str,
) -> dict[str, Any]:
    """Merge raw metadata with the Bedrock outputs into the processed record schema."""
    merged: dict[str, Any] = {
        **{key: raw.get(key) for key in RAW_CASE_FIELDS if key != "status"},
        "Case_Retrieval_Date": raw.get("Case_Retrieval_Date"),
        "Case_Summary": summary,
        "RCA_Category": rca_category,
        "RCA_Reason": rca_reason,
        "RCA_Retrieval_Date": rca_date,
        "Lifecycle_Category": lifecycle_category,
        "Lifecycle_Reason": lifecycle_reason,
        "Lifecycle_Retrieval_Date": lifecycle_date,
        "Model_Id": model_id,
        "Prompt_Version": prompt_version,
    }
    return {field: merged.get(field) for field in PROCESSED_FIELDS}
