"""RCA and resilience-lifecycle classification (Bedrock calls 2 and 3)."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from aws_lambda_powertools import Metrics
from aws_lambda_powertools.metrics import MetricUnit

from common.bedrock import BedrockResponse, Message, invoke_bedrock
from common.categories import (
    LIFECYCLE_CATEGORIES,
    RCA_CATEGORIES,
    UNCLASSIFIED,
    format_category_list,
    normalise_category,
)
from common.json_extract import extract_first_json_object
from common.templates import LIFECYCLE_TEMPLATE, RCA_TEMPLATE, load_template, render

MAX_REASON_CHARS = 500

Invoker = Callable[..., BedrockResponse]


@dataclass(frozen=True)
class ClassificationSpec:
    """Describes one classification task."""

    label: str
    template_name: str
    category_key: str
    reason_key: str
    categories: Mapping[str, str]


RCA_SPEC = ClassificationSpec("RCA", RCA_TEMPLATE, "RCA_Category", "RCA_Reason", RCA_CATEGORIES)
LIFECYCLE_SPEC = ClassificationSpec(
    "Lifecycle", LIFECYCLE_TEMPLATE, "Lifecycle_Category", "Lifecycle_Reason", LIFECYCLE_CATEGORIES
)


@dataclass(frozen=True)
class ClassificationResult:
    """Outcome of one classification."""

    category: str
    reason: str
    attempts: int
    model_id: str


def build_prompt(summary: str, spec: ClassificationSpec) -> str:
    """Render the classification template with the shared category list."""
    return render(
        load_template(spec.template_name),
        categories=format_category_list(spec.categories),
        summary=summary,
    )


def parse_classification(text: str, spec: ClassificationSpec) -> tuple[str, str] | str:
    """Parse model output into ``(category, reason)``, or return a description of the problem."""
    payload = extract_first_json_object(text)
    if payload is None:
        return "the response did not contain a JSON object"
    category = normalise_category(payload.get(spec.category_key), spec.categories)
    if category is None:
        return f"{spec.category_key} {payload.get(spec.category_key)!r} is not one of the allowed categories"
    reason = payload.get(spec.reason_key)
    if not isinstance(reason, str) or not reason.strip():
        return f"{spec.reason_key} is missing or empty"
    return category, " ".join(reason.split())[:MAX_REASON_CHARS]


def _corrective_prompt(problem: str, spec: ClassificationSpec) -> str:
    allowed = ", ".join(spec.categories)
    return (
        f"Your previous response could not be used because {problem}. Reply with only one JSON object "
        f'of the form {{"{spec.category_key}": "<category>", "{spec.reason_key}": "<one sentence>"}} '
        f"where <category> is exactly one of: {allowed}. Do not add any other text."
    )


def classify(
    summary: str,
    spec: ClassificationSpec,
    *,
    invoke: Invoker = invoke_bedrock,
    metrics: Metrics | None = None,
) -> ClassificationResult:
    """Classify ``summary`` into exactly one category of ``spec``.

    Invalid or malformed output triggers one corrective retry. If that also fails, the case is
    marked ``Unclassified`` rather than failing the workflow.
    """
    conversation: list[Message] = [{"role": "user", "content": build_prompt(summary, spec)}]
    response = invoke(conversation, metrics=metrics)
    parsed = parse_classification(response.text, spec)
    if isinstance(parsed, tuple):
        return ClassificationResult(parsed[0], parsed[1], 1, response.model_id)

    if metrics:
        metrics.add_metric(name="ClassificationRetries", unit=MetricUnit.Count, value=1)
    conversation = [
        *conversation,
        {"role": "assistant", "content": response.text or "(empty)"},
        {"role": "user", "content": _corrective_prompt(parsed, spec)},
    ]
    retry = invoke(conversation, metrics=metrics)
    reparsed = parse_classification(retry.text, spec)
    if isinstance(reparsed, tuple):
        return ClassificationResult(reparsed[0], reparsed[1], 2, retry.model_id)

    if metrics:
        metrics.add_metric(name="CasesUnclassified", unit=MetricUnit.Count, value=1)
    return ClassificationResult(
        UNCLASSIFIED,
        f"Model output could not be classified: {reparsed}"[:MAX_REASON_CHARS],
        2,
        retry.model_id,
    )
