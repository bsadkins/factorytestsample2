import json

import pytest
from lifecycle_analysis import app as lifecycle_app
from rca_analysis import app as rca_app

from common.categories import UNCLASSIFIED
from common.errors import ServiceUnavailableException, ValidationError

SUMMARY = "The customer hit the Lambda concurrency quota during a launch and requests were throttled for an hour."


def test_rca_handler_parses_fenced_json(fake_bedrock, lambda_context):
    fake_bedrock.queue('```json\n{"RCA_Category": "Limit reached", "RCA_Reason": "The quota was hit."}\n```')
    result = rca_app.handler({"summary": SUMMARY, "displayId": "1"}, lambda_context)
    assert result["RCA_Category"] == "Limit reached"
    assert result["RCA_Reason"] == "The quota was hit."
    assert result["RCA_Retrieval_Date"].endswith("Z")
    prompt = fake_bedrock.prompts[0][0]["content"][0]["text"]
    assert SUMMARY in prompt
    assert "- Limit reached:" in prompt


def test_rca_handler_corrective_retry_then_unclassified(fake_bedrock, lambda_context, emitted_metrics):
    fake_bedrock.queue(
        'I would say {"RCA_Category": "Quota", "RCA_Reason": "x"}',
        "Sorry, I cannot decide.",
    )
    result = rca_app.handler({"summary": SUMMARY}, lambda_context)
    assert result["RCA_Category"] == UNCLASSIFIED
    assert len(fake_bedrock.requests) == 2
    metrics = emitted_metrics()
    assert metrics["ClassificationRetries"] == 1
    assert metrics["CasesUnclassified"] == 1


def test_rca_handler_requires_summary(fake_bedrock, lambda_context):
    with pytest.raises(ValidationError):
        rca_app.handler({"summary": ""}, lambda_context)


def test_lifecycle_handler(fake_bedrock, lambda_context):
    fake_bedrock.queue(
        json.dumps({"Lifecycle_Category": "Load Testing", "Lifecycle_Reason": "Load tests would find the quota."}),
    )
    result = lifecycle_app.handler({"summary": SUMMARY, "displayId": "1"}, lambda_context)
    assert result == {
        "Lifecycle_Category": "Load Testing",
        "Lifecycle_Reason": "Load tests would find the quota.",
        "Lifecycle_Retrieval_Date": result["Lifecycle_Retrieval_Date"],
    }
    assert "- Fault Injection and GameDay:" in fake_bedrock.prompts[0][0]["content"][0]["text"]


def test_lifecycle_handler_corrective_retry_succeeds(fake_bedrock, lambda_context):
    fake_bedrock.queue(
        json.dumps({"Lifecycle_Category": "Throttling", "Lifecycle_Reason": "x"}),
        json.dumps({"Lifecycle_Category": "monitoring", "Lifecycle_Reason": "Quota dashboards."}),
    )
    result = lifecycle_app.handler({"summary": SUMMARY}, lambda_context)
    assert result["Lifecycle_Category"] == "Monitoring"
    corrective = fake_bedrock.prompts[1][2]["content"][0]["text"]
    assert "'Throttling' is not one of the allowed categories" in corrective


def test_lifecycle_handler_propagates_service_unavailable(fake_bedrock, lambda_context, make_client_error):
    fake_bedrock.queue(make_client_error("ServiceUnavailableException", "InvokeModel"))
    with pytest.raises(ServiceUnavailableException):
        lifecycle_app.handler({"summary": SUMMARY}, lambda_context)
