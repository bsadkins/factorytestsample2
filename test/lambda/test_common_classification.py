import json

import pytest
from aws_lambda_powertools import Metrics

from common import classification
from common.bedrock import BedrockResponse
from common.categories import LIFECYCLE_CATEGORIES, RCA_CATEGORIES, UNCLASSIFIED

MODEL = "global.anthropic.claude-haiku-4-5-20251001-v1:0"
SUMMARY = "The customer hit the Lambda concurrent executions quota during a launch and requests were throttled."


class ScriptedInvoker:
    def __init__(self, *texts: str) -> None:
        self.texts = list(texts)
        self.conversations: list[list[dict[str, str]]] = []

    def __call__(self, conversation, *, metrics=None):
        self.conversations.append([dict(message) for message in conversation])
        return BedrockResponse(self.texts.pop(0), 10, 10, 1.0, MODEL, "end_turn")


def rca(category: str, reason: str = "The concurrency quota was reached.") -> str:
    return json.dumps({"RCA_Category": category, "RCA_Reason": reason})


@pytest.mark.parametrize("spec", [classification.RCA_SPEC, classification.LIFECYCLE_SPEC])
def test_build_prompt_lists_every_category_and_the_summary(spec):
    prompt = classification.build_prompt(SUMMARY, spec)
    for name, definition in spec.categories.items():
        assert f"- {name}: {definition}" in prompt
    assert SUMMARY in prompt
    assert "{categories}" not in prompt
    assert "{summary}" not in prompt


def test_parse_classification_success_and_normalisation():
    text = '```json\n{"RCA_Category": " limit reached ", "RCA_Reason": "  The   quota\\nwas hit. "}\n```'
    assert classification.parse_classification(text, classification.RCA_SPEC) == ("Limit reached", "The quota was hit.")


def test_parse_classification_truncates_long_reason():
    category, reason = classification.parse_classification(rca("Throttling", "x" * 900), classification.RCA_SPEC)
    assert category == "Throttling"
    assert len(reason) == classification.MAX_REASON_CHARS


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("I think it is Throttling.", "did not contain a JSON object"),
        (rca("Rate Limiting"), "is not one of the allowed categories"),
        (rca(UNCLASSIFIED), "is not one of the allowed categories"),
        ('{"RCA_Category": "Throttling"}', "RCA_Reason is missing or empty"),
        (rca("Throttling", "   "), "RCA_Reason is missing or empty"),
        ('{"Lifecycle_Category": "Monitoring", "Lifecycle_Reason": "x"}', "RCA_Category None"),
    ],
)
def test_parse_classification_problems(text, problem):
    result = classification.parse_classification(text, classification.RCA_SPEC)
    assert isinstance(result, str)
    assert problem in result


def test_classify_first_attempt():
    invoker = ScriptedInvoker("Here you go:\n" + rca("Throttling"))
    result = classification.classify(SUMMARY, classification.RCA_SPEC, invoke=invoker)
    assert result == classification.ClassificationResult("Throttling", "The concurrency quota was reached.", 1, MODEL)
    assert len(invoker.conversations) == 1


def test_classify_corrective_retry_after_invalid_category(emitted_metrics):
    invoker = ScriptedInvoker(rca("Quota Exhaustion"), rca("Limit reached"))
    metrics = Metrics()
    result = classification.classify(SUMMARY, classification.RCA_SPEC, invoke=invoker, metrics=metrics)
    assert result.category == "Limit reached"
    assert result.attempts == 2
    corrective = invoker.conversations[1][2]["content"]
    assert "'Quota Exhaustion' is not one of the allowed categories" in corrective
    for name in RCA_CATEGORIES:
        assert name in corrective
    metrics.flush_metrics()
    emitted = emitted_metrics()
    assert emitted["ClassificationRetries"] == 1
    assert "CasesUnclassified" not in emitted


def test_classify_marks_unclassified_after_second_failure(emitted_metrics):
    invoker = ScriptedInvoker("", "Still not JSON")
    metrics = Metrics()
    result = classification.classify(SUMMARY, classification.LIFECYCLE_SPEC, invoke=invoker, metrics=metrics)
    assert result.category == UNCLASSIFIED
    assert result.attempts == 2
    assert result.reason.startswith("Model output could not be classified: the response did not contain")
    assert invoker.conversations[1][1]["content"] == "(empty)"
    for name in LIFECYCLE_CATEGORIES:
        assert name in invoker.conversations[1][2]["content"]
    metrics.flush_metrics()
    emitted = emitted_metrics()
    assert emitted["ClassificationRetries"] == 1
    assert emitted["CasesUnclassified"] == 1


def test_classify_without_metrics_still_falls_back():
    invoker = ScriptedInvoker(rca("Nope"), rca("Nope"))
    assert classification.classify(SUMMARY, classification.RCA_SPEC, invoke=invoker).category == UNCLASSIFIED
