import pytest
from aws_lambda_powertools import Metrics
from botocore.exceptions import ClientError

from common import bedrock
from common.errors import ConfigurationError, ServiceUnavailableException, ThrottlingException

HAIKU = "global.anthropic.claude-haiku-4-5-20251001-v1:0"
SONNET = "global.anthropic.claude-sonnet-4-5-20250929-v1:0"


def test_configured_model_id(monkeypatch):
    monkeypatch.delenv("BEDROCK_MODEL_ID")
    assert bedrock.configured_model_id() == bedrock.DEFAULT_MODEL_ID == HAIKU
    monkeypatch.setenv("BEDROCK_MODEL_ID", SONNET)
    assert bedrock.configured_model_id() == SONNET
    monkeypatch.setenv("BEDROCK_MODEL_ID", "anthropic.claude-3-opus")
    with pytest.raises(ConfigurationError):
        bedrock.configured_model_id()


def test_configured_max_tokens(monkeypatch):
    monkeypatch.delenv("BEDROCK_MAX_TOKENS")
    assert bedrock.configured_max_tokens() == 1000
    monkeypatch.setenv("BEDROCK_MAX_TOKENS", "2048")
    assert bedrock.configured_max_tokens() == 2048


def test_build_request_body():
    body = bedrock.build_request_body([{"role": "user", "content": "Hi"}], max_tokens=10, system="Be brief")
    assert body == {
        "anthropic_version": "bedrock-2023-05-31",
        "max_tokens": 10,
        "temperature": 0.0,
        "messages": [{"role": "user", "content": [{"type": "text", "text": "Hi"}]}],
        "system": "Be brief",
    }
    assert "system" not in bedrock.build_request_body([], max_tokens=10)
    assert "top_p" not in body


def test_invoke_bedrock_with_string_prompt(fake_bedrock, emitted_metrics):
    fake_bedrock.queue("  The answer.  ")
    metrics = Metrics()
    result = bedrock.invoke_bedrock("Question?", metrics=metrics)
    assert result.text == "The answer."
    assert result.input_tokens == 120
    assert result.output_tokens == 80
    assert result.model_id == HAIKU
    assert result.stop_reason == "end_turn"
    assert result.latency_ms >= 0
    request = fake_bedrock.requests[0]
    assert request["modelId"] == HAIKU
    assert request["contentType"] == "application/json"
    assert request["body"]["anthropic_version"] == "bedrock-2023-05-31"
    assert request["body"]["max_tokens"] == 1000
    assert request["body"]["messages"] == [{"role": "user", "content": [{"type": "text", "text": "Question?"}]}]
    metrics.flush_metrics()
    emitted = emitted_metrics()
    assert emitted["BedrockInputTokens"] == 120
    assert emitted["BedrockOutputTokens"] == 80
    assert "BedrockLatency" in emitted


def test_invoke_bedrock_with_conversation_and_overrides(fake_bedrock):
    fake_bedrock.queue("ok")
    conversation = [
        {"role": "user", "content": "One"},
        {"role": "assistant", "content": "Two"},
        {"role": "user", "content": "Three"},
    ]
    bedrock.invoke_bedrock(conversation, model_id=SONNET, max_tokens=50, system="sys", temperature=0.3)
    body = fake_bedrock.requests[0]["body"]
    assert fake_bedrock.requests[0]["modelId"] == SONNET
    assert [message["role"] for message in body["messages"]] == ["user", "assistant", "user"]
    assert body["max_tokens"] == 50
    assert body["system"] == "sys"
    assert body["temperature"] == 0.3


def test_invoke_bedrock_rejects_unapproved_model_override(fake_bedrock):
    with pytest.raises(ConfigurationError):
        bedrock.invoke_bedrock("x", model_id="anthropic.claude-v2")
    assert fake_bedrock.requests == []


def test_invoke_bedrock_ignores_non_text_blocks(fake_bedrock, monkeypatch):
    class MixedBlocks:
        def invoke_model(self, **kwargs):
            import io
            import json

            payload = {"content": [{"type": "tool_use", "id": "x"}, {"type": "text", "text": "Hello"}]}
            return {"body": io.BytesIO(json.dumps(payload).encode())}

    bedrock.set_client(MixedBlocks())
    result = bedrock.invoke_bedrock("x")
    assert result.text == "Hello"
    assert result.input_tokens == 0
    assert result.stop_reason is None


@pytest.mark.parametrize("code", ["ThrottlingException", "TooManyRequestsException"])
def test_invoke_bedrock_throttling(fake_bedrock, make_client_error, emitted_metrics, code):
    fake_bedrock.queue(make_client_error(code, "InvokeModel"))
    metrics = Metrics()
    with pytest.raises(ThrottlingException):
        bedrock.invoke_bedrock("x", metrics=metrics)
    metrics.flush_metrics()
    assert emitted_metrics()["BedrockThrottles"] == 1


def test_invoke_bedrock_throttling_without_metrics(fake_bedrock, make_client_error):
    fake_bedrock.queue(make_client_error("ThrottlingException", "InvokeModel"))
    with pytest.raises(ThrottlingException):
        bedrock.invoke_bedrock("x")


@pytest.mark.parametrize("code", ["ServiceUnavailableException", "ModelNotReadyException", "InternalServerException"])
def test_invoke_bedrock_unavailable(fake_bedrock, make_client_error, code):
    fake_bedrock.queue(make_client_error(code, "InvokeModel"))
    with pytest.raises(ServiceUnavailableException):
        bedrock.invoke_bedrock("x")


def test_invoke_bedrock_other_errors_propagate(fake_bedrock, make_client_error):
    fake_bedrock.queue(make_client_error("ValidationException", "InvokeModel"))
    with pytest.raises(ClientError):
        bedrock.invoke_bedrock("x")


def test_exception_class_names_match_state_machine_retry_rules():
    assert ThrottlingException.__name__ == "ThrottlingException"
    assert ServiceUnavailableException.__name__ == "ServiceUnavailableException"


def test_default_client_is_created_lazily():
    bedrock.set_client(None)
    client = bedrock._bedrock_client()
    assert client.meta.service_model.service_name == "bedrock-runtime"
    assert bedrock._bedrock_client() is client
