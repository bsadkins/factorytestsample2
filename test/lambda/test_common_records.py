import json
import re
from pathlib import Path

from common import records

ACCOUNT = "222222222222"
CASE = {
    "caseId": "case-222222222222-muen-2026-abc123",
    "displayId": "17000000001",
    "subject": "ALB returning 504",
    "serviceCode": "elastic-load-balancing",
    "categoryCode": "performance",
    "severityCode": "high",
    "submittedBy": "ops@example.com",
    "timeCreated": "2026-01-02T03:04:05.000Z",
    "status": "resolved",
    "recentCommunications": {"communications": []},
}


def test_utc_now_iso_format():
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", records.utc_now_iso())


def test_build_raw_case_keeps_metadata_only():
    raw = records.build_raw_case(CASE, ACCOUNT, "Workloads Prod", "20260101T000000Z")
    assert set(raw) == {*records.RAW_CASE_FIELDS, "accountId", "accountName", "runId", "Case_Retrieval_Date"}
    assert raw["displayId"] == "17000000001"
    assert raw["accountId"] == ACCOUNT
    assert raw["runId"] == "20260101T000000Z"
    assert "recentCommunications" not in raw


def test_build_annotation_orders_communications_oldest_first():
    communications = [
        {"timeCreated": "2026-01-02T10:00:00Z", "submittedBy": "Amazon Web Services", "body": " Try this. "},
        {"timeCreated": "2026-01-02T09:00:00Z", "submittedBy": "ops@example.com", "body": "It broke.", "x": 1},
        {"timeCreated": "2026-01-02T11:00:00Z", "body": "Thanks"},
    ]
    annotation = records.build_annotation("case-1", communications)
    assert annotation["caseId"] == "case-1"
    assert annotation["communicationCount"] == 3
    assert [item["body"] for item in annotation["communications"]] == ["It broke.", " Try this. ", "Thanks"]
    assert set(annotation["communications"][0]) == {"timeCreated", "submittedBy", "body"}
    assert annotation["annotationText"] == (
        "[2026-01-02T09:00:00Z] ops@example.com:\nIt broke.\n\n"
        "[2026-01-02T10:00:00Z] Amazon Web Services:\nTry this.\n\n"
        "[2026-01-02T11:00:00Z] unknown:\nThanks"
    )


def test_build_annotation_empty():
    annotation = records.build_annotation("case-1", [])
    assert annotation["communicationCount"] == 0
    assert annotation["annotationText"] == ""


def test_processed_fields_come_from_shared_json():
    path = Path(records.__file__).parent / "processed_record_fields.json"
    assert json.loads(path.read_text(encoding="utf-8"))["fields"] == list(records.PROCESSED_FIELDS)
    assert len(records.PROCESSED_FIELDS) == 18


def test_build_processed_record_has_exactly_the_schema_fields():
    raw = records.build_raw_case(CASE, ACCOUNT, "Workloads Prod", "run")
    record = records.build_processed_record(
        raw,
        summary="Summary.",
        rca_category="Throttling",
        rca_reason="Reason.",
        rca_date="2026-01-03T00:00:00Z",
        lifecycle_category="Load Testing",
        lifecycle_reason="Reason two.",
        lifecycle_date="2026-01-03T00:00:01Z",
        model_id="global.anthropic.claude-haiku-4-5-20251001-v1:0",
        prompt_version="1.0.0",
    )
    assert list(record) == list(records.PROCESSED_FIELDS)
    assert record["caseId"] == CASE["caseId"]
    assert record["Case_Retrieval_Date"] == raw["Case_Retrieval_Date"]
    assert record["RCA_Category"] == "Throttling"
    assert record["Prompt_Version"] == "1.0.0"
    assert "status" not in record
