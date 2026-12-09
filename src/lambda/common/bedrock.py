"""Amazon Bedrock invocation using the Anthropic messages format."""

import json
import os
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, TypedDict

from aws_lambda_powertools import Metrics
from aws_lambda_powertools.metrics import MetricUnit
from botocore.config import Config
from botocore.exceptions import ClientError

from common.aws import error_code
from common.errors import ConfigurationError, ServiceUnavailableException, ThrottlingException

ANTHROPIC_VERSION = "bedrock-2023-05-31"
APPROVED_MODEL_IDS = frozenset(
    {
        "global.anthropic.claude-haiku-4-5-20251001-v1:0",
        "global.anthropic.claude-sonnet-4-5-20250929-v1:0",
    }
)
DEFAULT_MODEL_ID = "global.anthropic.claude-haiku-4-5-20251001-v1:0"
DEFAULT_MAX_TOKENS = 1000

_THROTTLE_CODES = frozenset({"ThrottlingException", "TooManyRequestsException"})
_UNAVAILABLE_CODES = frozenset({"ServiceUnavailableException", "ModelNotReadyException", "InternalServerException"})

# Keep in-function retries short; Step Functions owns the long backoff.
_BEDROCK_CONFIG = Config(retries={"max_attempts": 3, "mode": "adaptive"}, read_timeout=120, connect_timeout=5)
_client: Any = None


class Message(TypedDict):
    """One turn of an Anthropic messages conversation."""

    role: str
    content: str


@dataclass(frozen=True)
class BedrockResponse:
    """Text and usage returned by one model invocation."""

    text: str
    input_tokens: int
    output_tokens: int
    latency_ms: float
    model_id: str
    stop_reason: str | None


def _bedrock_client() -> Any:
    global _client
    if _client is None:
        import boto3

        _client = boto3.session.Session().client("bedrock-runtime", config=_BEDROCK_CONFIG)
    return _client


def set_client(client: Any) -> None:
    """Override the Bedrock runtime client (used by tests)."""
    global _client
    _client = client


def configured_model_id() -> str:
    """Return the approved model ID from ``BEDROCK_MODEL_ID``."""
    model_id = os.environ.get("BEDROCK_MODEL_ID", DEFAULT_MODEL_ID)
    if model_id not in APPROVED_MODEL_IDS:
        raise ConfigurationError(f"Model {model_id} is not an approved model")
    return model_id


def configured_max_tokens() -> int:
    """Return ``BEDROCK_MAX_TOKENS`` or the default."""
    return int(os.environ.get("BEDROCK_MAX_TOKENS", str(DEFAULT_MAX_TOKENS)))


def build_request_body(
    messages: Sequence[Message], *, max_tokens: int, system: str | None = None, temperature: float = 0.0
) -> dict[str, Any]:
    """Build an Anthropic messages request body for ``InvokeModel``."""
    body: dict[str, Any] = {
        "anthropic_version": ANTHROPIC_VERSION,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "messages": [
            {"role": message["role"], "content": [{"type": "text", "text": message["content"]}]} for message in messages
        ],
    }
    if system:
        body["system"] = system
    return body


def invoke_bedrock(
    prompt: str | Sequence[Message],
    *,
    model_id: str | None = None,
    max_tokens: int | None = None,
    system: str | None = None,
    temperature: float = 0.0,
    metrics: Metrics | None = None,
) -> BedrockResponse:
    """Invoke the configured Claude model and return its text output.

    Args:
        prompt: a user prompt, or a full list of conversation turns.
        model_id: override for the approved model ID.
        max_tokens: override for ``BEDROCK_MAX_TOKENS``.
        system: optional system prompt.
        temperature: sampling temperature. Claude 4.5 models reject ``top_p`` alongside it.
        metrics: when given, latency, token and throttle metrics are recorded.

    Raises:
        ThrottlingException: Bedrock throttled the call after in-function retries.
        ServiceUnavailableException: Bedrock or the model was temporarily unavailable.
    """
    resolved_model = model_id or configured_model_id()
    if resolved_model not in APPROVED_MODEL_IDS:
        raise ConfigurationError(f"Model {resolved_model} is not an approved model")
    messages: Sequence[Message] = [{"role": "user", "content": prompt}] if isinstance(prompt, str) else prompt
    body = build_request_body(
        messages, max_tokens=max_tokens or configured_max_tokens(), system=system, temperature=temperature
    )
    started = time.perf_counter()
    try:
        response = _bedrock_client().invoke_model(
            modelId=resolved_model,
            contentType="application/json",
            accept="application/json",
            body=json.dumps(body),
        )
    except ClientError as exc:
        code = error_code(exc)
        if code in _THROTTLE_CODES:
            if metrics:
                metrics.add_metric(name="BedrockThrottles", unit=MetricUnit.Count, value=1)
            raise ThrottlingException(str(exc)) from exc
        if code in _UNAVAILABLE_CODES:
            raise ServiceUnavailableException(str(exc)) from exc
        raise
    latency_ms = (time.perf_counter() - started) * 1000
    payload = json.loads(response["body"].read())
    text = "".join(block.get("text", "") for block in payload.get("content", []) if block.get("type") == "text")
    usage = payload.get("usage", {})
    result = BedrockResponse(
        text=text.strip(),
        input_tokens=int(usage.get("input_tokens", 0)),
        output_tokens=int(usage.get("output_tokens", 0)),
        latency_ms=latency_ms,
        model_id=resolved_model,
        stop_reason=payload.get("stop_reason"),
    )
    if metrics:
        metrics.add_metric(name="BedrockLatency", unit=MetricUnit.Milliseconds, value=latency_ms)
        metrics.add_metric(name="BedrockInputTokens", unit=MetricUnit.Count, value=result.input_tokens)
        metrics.add_metric(name="BedrockOutputTokens", unit=MetricUnit.Count, value=result.output_tokens)
    return result
