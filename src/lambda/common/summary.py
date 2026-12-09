"""Case summary generation and validation (Bedrock call 1)."""

import re
from collections.abc import Callable
from dataclasses import dataclass

from aws_lambda_powertools import Metrics
from aws_lambda_powertools.metrics import MetricUnit

from common.bedrock import BedrockResponse, Message, invoke_bedrock
from common.templates import SUMMARY_TEMPLATE, load_template, render

SUMMARY_MIN_CHARS = 600
SUMMARY_MAX_CHARS = 650
MAX_ANNOTATION_CHARS = 150_000
MAX_ATTEMPTS = 3

_HEADER_LINE = re.compile(r"^\s*(#{1,6}\s.*|[A-Z][A-Za-z ]{0,40}:\s*)$")
_META_LINE = re.compile(
    r"^\s*[\(\[]?\s*(character count|char count|characters|word count|length|self[- ]?(audit|check))\b.*$",
    re.IGNORECASE,
)
_PREAMBLE = re.compile(r"^\s*(here is|here's|below is)\b[^\n]*?(summary)[^\n]*:\s*", re.IGNORECASE)
_LABEL = re.compile(r"^\s*(\*\*)?summary(\*\*)?\s*:\s*", re.IGNORECASE)
_INLINE_COUNT = re.compile(r"\s*[\(\[]\s*\d{2,4}\s*(characters|chars)\s*[\)\]]\s*$", re.IGNORECASE)
_MARKDOWN = re.compile(r"(\*\*|__|`)")
_BULLET = re.compile(r"^\s*([-*\u2022]|\d+\.)\s+")

Invoker = Callable[..., BedrockResponse]


@dataclass(frozen=True)
class SummaryResult:
    """A generated summary and how it was produced."""

    text: str
    attempts: int
    within_range: bool
    model_id: str


def truncate_annotation(annotation: str, limit: int = MAX_ANNOTATION_CHARS) -> str:
    """Keep the start and end of very long conversations so the prompt fits comfortably."""
    if len(annotation) <= limit:
        return annotation
    head = annotation[: limit // 2]
    tail = annotation[-(limit // 2) :]
    return f"{head}\n\n[... conversation truncated ...]\n\n{tail}"


def clean_summary(text: str) -> str:
    """Strip headers, labels, character counts, markdown and preamble; return one paragraph."""
    text = text.replace("```", "")
    kept: list[str] = []
    for line in text.splitlines():
        if not line.strip() or _HEADER_LINE.match(line) or _META_LINE.match(line):
            continue
        line = _BULLET.sub("", line)
        kept.append(line.strip())
    cleaned = " ".join(kept)
    cleaned = _PREAMBLE.sub("", cleaned)
    cleaned = _LABEL.sub("", cleaned)
    cleaned = _MARKDOWN.sub("", cleaned)
    cleaned = _INLINE_COUNT.sub("", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def is_within_range(text: str) -> bool:
    """Return ``True`` if ``text`` is 600 to 650 characters long."""
    return SUMMARY_MIN_CHARS <= len(text) <= SUMMARY_MAX_CHARS


def fit_to_length(text: str) -> str:
    """Trim an over-long summary at the last sentence end that keeps it within range.

    Returns the input unchanged when no such sentence boundary exists.
    """
    if len(text) <= SUMMARY_MAX_CHARS:
        return text
    window = text[: SUMMARY_MAX_CHARS + 1]
    for match in reversed(list(re.finditer(r"[.!?](\s|$)", window))):
        candidate = window[: match.start() + 1].strip()
        if len(candidate) >= SUMMARY_MIN_CHARS:
            return candidate
        break
    return text


def _corrective_prompt(previous: str) -> str:
    return (
        f"Your previous summary was {len(previous)} characters long. Rewrite it so it is between "
        f"{SUMMARY_MIN_CHARS} and {SUMMARY_MAX_CHARS} characters, as 4 to 6 sentences of plain prose in "
        "one paragraph. Return only the summary prose: no headers, character counts, notes or preamble."
    )


def generate_summary(
    annotation: str, *, invoke: Invoker = invoke_bedrock, metrics: Metrics | None = None
) -> SummaryResult:
    """Generate a 600-650 character plain-prose summary of a case conversation.

    Up to two corrective follow-ups are sent when the length is out of range. If the result is still
    out of range, an over-long answer is trimmed at a sentence boundary where possible, the closest
    attempt is kept, and the ``SummaryLengthOutOfRange`` metric is recorded.
    """
    prompt = render(load_template(SUMMARY_TEMPLATE), case_annotation=truncate_annotation(annotation))
    conversation: list[Message] = [{"role": "user", "content": prompt}]
    best = ""
    model_id = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        response = invoke(conversation, metrics=metrics)
        model_id = response.model_id
        candidate = fit_to_length(clean_summary(response.text))
        if is_within_range(candidate):
            return SummaryResult(text=candidate, attempts=attempt, within_range=True, model_id=model_id)
        if not best or abs(len(candidate) - 625) < abs(len(best) - 625):
            best = candidate
        conversation = [
            *conversation,
            {"role": "assistant", "content": response.text or "(empty)"},
            {"role": "user", "content": _corrective_prompt(candidate)},
        ]
    if metrics:
        metrics.add_metric(name="SummaryLengthOutOfRange", unit=MetricUnit.Count, value=1)
    return SummaryResult(text=best, attempts=MAX_ATTEMPTS, within_range=False, model_id=model_id)
