import pytest
from botocore.exceptions import ClientError
from update_case_metadata import app

from common.errors import ValidationError
from common.records import PROCESSED_FIELDS
from common.s3 import case_key

ACCOUNT = "222222222222"
RAW = "test-case-raw"
PROCESSED = "test-case-processed"
KEY = case_key(ACCOUNT, "17000000001")
RAW_RECORD = {
    "caseId": "case-1",
    "displayId": "17000000001",
    "subject": "ALB 504s",
    "serviceCode": "elastic-load-balancing",
    "categoryCode": "performance",
    "severityCode": "high",
    "submittedBy": "ops@example.com",
    "timeCreated": "2026-01-02T03:04:05.000Z",
    "status": "resolved",
    "accountId": ACCOUNT,
    "accountName": "Workloads",
    "runId": "r",
    "Case_Retrieval_Date": "2026-01-03T00:00:00Z",
}


def event(**overrides) -> dict:
    payload = {
        "accountId": ACCOUNT,
        "caseId": "case-1",
        "displayId": "17000000001",
        "summary": {
            "Case_Summary": "A summary.",
            "Summary_Retrieval_Date": "2026-01-03T00:01:00Z",
            "Model_Id": "global.anthropic.claude-haiku-4-5-20251001-v1:0",
            "Prompt_Version": "1.0.0",
        },
        "rca": {"RCA_Category": "Throttling", "RCA_Reason": "R.", "RCA_Retrieval_Date": "2026-01-03T00:02:00Z"},
        "lifecycle": {
            "Lifecycle_Category": "Load Testing",
            "Lifecycle_Reason": "L.",
            "Lifecycle_Retrieval_Date": "2026-01-03T00:03:00Z",
        },
    }
    payload.update(overrides)
    return payload


def test_handler_writes_complete_processed_record(resources, lambda_context, emitted_metrics):
    resources.put_json(RAW, KEY, RAW_RECORD)
    assert app.handler(event(), lambda_context) == {"processedKey": KEY}
    record = resources.get_json(PROCESSED, KEY)
    assert list(record) == list(PROCESSED_FIELDS)
    assert record["subject"] == "ALB 504s"
    assert record["Case_Summary"] == "A summary."
    assert record["RCA_Category"] == "Throttling"
    assert record["Lifecycle_Category"] == "Load Testing"
    assert record["Lifecycle_Retrieval_Date"] == "2026-01-03T00:03:00Z"
    assert record["Model_Id"] == "global.anthropic.claude-haiku-4-5-20251001-v1:0"
    assert record["Prompt_Version"] == "1.0.0"
    assert record["Case_Retrieval_Date"] == "2026-01-03T00:00:00Z"
    assert emitted_metrics()["CasesProcessed"] == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"summary": None},
        {"rca": {"RCA_Category": "Throttling"}},
        {"lifecycle": "Load Testing"},
        {"displayId": "bad/id"},
    ],
)
def test_handler_rejects_incomplete_input_without_writing(resources, lambda_context, overrides):
    resources.put_json(RAW, KEY, RAW_RECORD)
    with pytest.raises(ValidationError):
        app.handler(event(**overrides), lambda_context)
    assert resources.keys(PROCESSED) == []


def test_handler_fails_without_raw_record(resources, lambda_context):
    with pytest.raises(ClientError):
        app.handler(event(), lambda_context)
    assert resources.keys(PROCESSED) == []
