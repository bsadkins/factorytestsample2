"""Offline prompt regression tests: canned model outputs through the production parsing code."""

import re

import pytest

from common.bedrock import BedrockResponse
from common.categories import LIFECYCLE_CATEGORIES, RCA_CATEGORIES, UNCLASSIFIED
from common.classification import LIFECYCLE_SPEC, RCA_SPEC, classify, parse_classification
from common.summary import SUMMARY_MAX_CHARS, SUMMARY_MIN_CHARS, clean_summary, fit_to_length, generate_summary

MODEL = "global.anthropic.claude-haiku-4-5-20251001-v1:0"
SPECS = {"rca": RCA_SPEC, "lifecycle": LIFECYCLE_SPEC}


class Replay:
    """Replays canned outputs in order and records the conversations sent."""

    def __init__(self, *texts: str) -> None:
        self.texts = list(texts)
        self.conversations: list[list[dict[str, str]]] = []

    def __call__(self, conversation, *, metrics=None):
        self.conversations.append([dict(message) for message in conversation])
        return BedrockResponse(self.texts.pop(0), 0, 0, 0.0, MODEL, "end_turn")


def assert_plain_prose_summary(text: str) -> None:
    assert SUMMARY_MIN_CHARS <= len(text) <= SUMMARY_MAX_CHARS, len(text)
    assert "\n" not in text
    assert not re.search(r"(\*\*|__|`|^#|\s#{1,6}\s)", text)
    assert not re.search(r"\d+\s*(characters|chars)\b", text, flags=re.IGNORECASE)
    assert not re.search(r"(?i)^(here is|here's|summary\s*:)", text)
    assert not re.search(r"(?i)(character count|word count|self-check|self-audit)", text)
    sentences = [part for part in re.split(r"(?<=[.!?])\s+", text) if part]
    assert 4 <= len(sentences) <= 6, sentences


def test_fixtures_are_present(case_fixture):
    annotation = case_fixture["annotation"]
    assert annotation["communicationCount"] == len(annotation["communications"]) >= 2
    assert annotation["annotationText"]
    assert case_fixture["case"]["status"] == "resolved"
    assert "example.com" in annotation["annotationText"]


def test_good_summary_passes_unchanged(case_fixture):
    good = case_fixture["canned"]["summary"]["good"]
    assert fit_to_length(clean_summary(good)) == good
    assert_plain_prose_summary(good)


def test_repairable_summaries_are_cleaned(case_fixture):
    expected = case_fixture["canned"]["expected"]["Case_Summary"]
    for output in case_fixture["canned"]["summary"]["repairable"]:
        cleaned = fit_to_length(clean_summary(output))
        assert cleaned == expected, output
        assert_plain_prose_summary(cleaned)


def test_generate_summary_uses_case_annotation(case_fixture):
    replay = Replay(case_fixture["canned"]["summary"]["repairable"][1])
    result = generate_summary(case_fixture["annotation"]["annotationText"], invoke=replay)
    assert result.within_range
    assert result.attempts == 1
    assert_plain_prose_summary(result.text)
    prompt = replay.conversations[0][0]["content"]
    assert case_fixture["annotation"]["annotationText"] in prompt
    assert "{case_annotation}" not in prompt


@pytest.mark.parametrize("index", range(3))
def test_invalid_summary_triggers_corrective_retry(case_fixture, index):
    canned = case_fixture["canned"]["summary"]
    replay = Replay(canned["invalid"][index], canned["good"])
    result = generate_summary(case_fixture["annotation"]["annotationText"], invoke=replay)
    assert result.text == canned["good"]
    assert result.attempts == 2
    assert result.within_range
    corrective = replay.conversations[1][-1]["content"]
    assert "between 600 and 650 characters" in corrective


def test_summary_out_of_range_after_all_attempts_is_flagged(case_fixture):
    replay = Replay(*case_fixture["canned"]["summary"]["invalid"])
    result = generate_summary(case_fixture["annotation"]["annotationText"], invoke=replay)
    assert result.within_range is False
    assert result.attempts == 3


@pytest.mark.parametrize("task", ["rca", "lifecycle"])
def test_good_and_repairable_classifications_parse_to_one_valid_category(case_fixture, task):
    spec = SPECS[task]
    expected = case_fixture["canned"]["expected"][spec.category_key]
    assert expected in spec.categories
    for output in [case_fixture["canned"][task]["good"], *case_fixture["canned"][task]["repairable"]]:
        parsed = parse_classification(output, spec)
        assert isinstance(parsed, tuple), (output, parsed)
        category, reason = parsed
        assert category == expected
        assert reason
        assert len([name for name in spec.categories if name == category]) == 1


@pytest.mark.parametrize("task", ["rca", "lifecycle"])
def test_invalid_classification_is_corrected_on_retry(case_fixture, task):
    spec = SPECS[task]
    canned = case_fixture["canned"][task]
    summary = case_fixture["canned"]["summary"]["good"]
    for invalid in canned["invalid"]:
        assert isinstance(parse_classification(invalid, spec), str), invalid
        replay = Replay(invalid, canned["good"])
        result = classify(summary, spec, invoke=replay)
        assert result.category == case_fixture["canned"]["expected"][spec.category_key]
        assert result.attempts == 2
        assert "exactly one of" in replay.conversations[1][-1]["content"]


@pytest.mark.parametrize("task", ["rca", "lifecycle"])
def test_repeatedly_invalid_classification_becomes_unclassified(case_fixture, task):
    spec = SPECS[task]
    canned = case_fixture["canned"][task]
    result = classify(canned["good"], spec, invoke=Replay(canned["invalid"][0], canned["invalid"][-1]))
    assert result.category == UNCLASSIFIED
    assert result.category not in RCA_CATEGORIES
    assert result.category not in LIFECYCLE_CATEGORIES
