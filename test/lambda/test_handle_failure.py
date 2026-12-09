import json

import pytest
from handle_failure import app

from common.errors import ValidationError
from common.s3 import case_key

ACCOUNT = "222222222222"
RAW = "test-case-raw"
PROCESSED = "test-case-processed"


def failure_event(**overrides) -> dict:
    payload = {
        "accountId": ACCOUNT,
        "caseId": "case-1",
        "displayId": "17000000001",
        "runId": "20260101T000000Z",
        "attempt": 1,
        "error": {
            "Error": "ThrottlingException",
            "Cause": json.dumps({"errorMessage": "Rate exceeded", "errorType": "ThrottlingException"}),
        },
    }
    payload.update(overrides)
    return payload


def test_describe_error_variants():
    assert app.describe_error(failure_event()) == {"error": "ThrottlingException", "cause": "Rate exceeded"}
    assert app.describe_error({"error": {"Error": "States.Timeout", "Cause": "Task timed out"}}) == {
        "error": "States.Timeout",
        "cause": "Task timed out",
    }
    assert app.describe_error({"error": {"Cause": '["not", "a", "dict"]'}}) == {
        "error": "Unknown",
        "cause": '["not", "a", "dict"]',
    }
    assert app.describe_error({}) == {"error": "Unknown", "cause": ""}
    long_cause = app.describe_error({"error": {"Error": "E", "Cause": "x" * 5000}})
    assert len(long_cause["cause"]) == app.MAX_CAUSE_CHARS


def test_handler_marks_case_and_sends_to_dlq(resources, lambda_context, emitted_metrics):
    resources.put_json(RAW, case_key(ACCOUNT, "17000000001"), {"displayId": "17000000001"})

    result = app.handler(failure_event(), lambda_context)

    assert result == {"status": "queued-for-redrive", "error": "ThrottlingException", "cause": "Rate exceeded"}
    marker = resources.get_json(RAW, case_key(ACCOUNT, "17000000001", "failed.json"))
    assert marker["error"] == "ThrottlingException"
    assert marker["attempt"] == 1
    assert marker["runId"] == "20260101T000000Z"
    [dlq_message] = resources.messages("FAILED_CASES_QUEUE_URL")
    assert dlq_message["accountId"] == ACCOUNT
    assert dlq_message["caseId"] == "case-1"
    assert dlq_message["displayId"] == "17000000001"
    assert dlq_message["attempt"] == 2
    assert dlq_message["lastError"] == {"error": "ThrottlingException", "cause": "Rate exceeded"}
    assert dlq_message["failedAt"] == marker["failedAt"]
    # The processed bucket is only written by UpdateCaseMetadata, so a failure never leaves a partial record.
    assert resources.keys(PROCESSED) == []
    assert emitted_metrics()["CasesFailed"] == 1


def test_handler_defaults_run_id_and_attempt(resources, lambda_context):
    event = failure_event()
    del event["runId"]
    del event["attempt"]
    app.handler(event, lambda_context)
    [dlq_message] = resources.messages("FAILED_CASES_QUEUE_URL")
    assert dlq_message["runId"] == "manual"
    assert dlq_message["attempt"] == 2


def test_handler_rejects_invalid_keys(resources, lambda_context):
    with pytest.raises(ValidationError):
        app.handler(failure_event(accountId="nope"), lambda_context)
    assert resources.messages("FAILED_CASES_QUEUE_URL") == []
    assert resources.keys(RAW) == []
