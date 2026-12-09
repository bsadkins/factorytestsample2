import pytest
from case_summary import app

from common.errors import ValidationError
from common.s3 import case_key

ACCOUNT = "222222222222"
RAW = "test-case-raw"
MODEL = "global.anthropic.claude-haiku-4-5-20251001-v1:0"
EVENT = {"accountId": ACCOUNT, "caseId": "case-1", "displayId": "17000000001", "runId": "r", "attempt": 1}


@pytest.fixture
def annotation(resources):
    resources.put_json(
        RAW,
        case_key(ACCOUNT, "17000000001", "annotation.json"),
        {"caseId": "case-1", "annotationText": "[2026-01-02T09:00:00Z] ops@example.com:\nOur ALB returns 504s."},
    )


def test_handler_returns_summary_within_range(annotation, fake_bedrock, lambda_context, make_summary):
    fake_bedrock.queue(make_summary(625))
    result = app.handler(EVENT, lambda_context)
    assert result["Case_Summary"] == make_summary(625)
    assert result["Summary_Attempts"] == 1
    assert result["Model_Id"] == MODEL
    assert result["Prompt_Version"] == "1.0.0"
    assert result["Summary_Retrieval_Date"].endswith("Z")
    prompt = fake_bedrock.prompts[0][0]["content"][0]["text"]
    assert "Our ALB returns 504s." in prompt


def test_handler_corrective_retry_for_length(annotation, fake_bedrock, lambda_context, make_summary, emitted_metrics):
    fake_bedrock.queue("## Summary\nToo short.", make_summary(640))
    result = app.handler(EVENT, lambda_context)
    assert len(result["Case_Summary"]) == 640
    assert result["Summary_Attempts"] == 2
    assert len(fake_bedrock.requests) == 2
    assert "BedrockLatency" in emitted_metrics()


def test_handler_rejects_invalid_input(resources, fake_bedrock, lambda_context):
    with pytest.raises(ValidationError):
        app.handler({"accountId": "x", "displayId": "1"}, lambda_context)
    assert fake_bedrock.requests == []


def test_handler_propagates_bedrock_throttling(annotation, fake_bedrock, lambda_context, make_client_error):
    from common.errors import ThrottlingException

    fake_bedrock.queue(make_client_error("ThrottlingException", "InvokeModel"))
    with pytest.raises(ThrottlingException):
        app.handler(EVENT, lambda_context)
