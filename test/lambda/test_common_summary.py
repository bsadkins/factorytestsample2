from aws_lambda_powertools import Metrics

from common import summary
from common.bedrock import BedrockResponse

MODEL = "global.anthropic.claude-haiku-4-5-20251001-v1:0"


class ScriptedInvoker:
    """An ``invoke`` replacement that returns scripted texts and records each conversation."""

    def __init__(self, *texts: str) -> None:
        self.texts = list(texts)
        self.conversations: list[list[dict[str, str]]] = []

    def __call__(self, conversation, *, metrics=None):
        self.conversations.append([dict(message) for message in conversation])
        return BedrockResponse(self.texts.pop(0), 10, 10, 1.0, MODEL, "end_turn")


def test_truncate_annotation_keeps_head_and_tail():
    assert summary.truncate_annotation("short", limit=10) == "short"
    text = "A" * 10 + "B" * 10
    truncated = summary.truncate_annotation(text, limit=10)
    assert truncated.startswith("AAAAA")
    assert truncated.endswith("BBBBB")
    assert "[... conversation truncated ...]" in truncated


def test_clean_summary_removes_headers_labels_counts_markdown_and_preamble():
    raw = (
        "## Case Summary\n"
        "Summary:\n"
        "**Summary:** The customer reported `504` errors from an __Application Load Balancer__.\n"
        "- Support advised raising the health check grace period.\n"
        "```\n"
        "Character count: 612\n"
        "(Self-check: within range)\n"
    )
    assert summary.clean_summary(raw) == (
        "The customer reported 504 errors from an Application Load Balancer. "
        "Support advised raising the health check grace period."
    )


def test_clean_summary_strips_preamble_and_inline_count():
    raw = "Here is the summary of the case: The customer had a problem that was fixed. (612 characters)"
    assert summary.clean_summary(raw) == "The customer had a problem that was fixed."


def test_clean_summary_keeps_prose_with_colons():
    assert summary.clean_summary("The error was: AccessDenied when calling S3.") == (
        "The error was: AccessDenied when calling S3."
    )


def test_is_within_range_boundaries():
    assert not summary.is_within_range("x" * 599)
    assert summary.is_within_range("x" * 600)
    assert summary.is_within_range("x" * 650)
    assert not summary.is_within_range("x" * 651)


def test_fit_to_length_trims_at_last_sentence_boundary(make_summary):
    text = make_summary(620) + " An extra sentence pushes the summary past the limit."
    fitted = summary.fit_to_length(text)
    assert fitted == make_summary(620)


def test_fit_to_length_never_returns_more_than_650_characters():
    text = "a" * 650 + "." + " more" * 10
    assert summary.fit_to_length(text) == text
    boundary = "a" * 649 + ". more text follows here"
    assert summary.fit_to_length(boundary) == "a" * 649 + "."


def test_fit_to_length_leaves_text_when_no_good_boundary():
    short_first_sentence = "Short sentence. " + "b" * 700
    assert summary.fit_to_length(short_first_sentence) == short_first_sentence
    assert summary.fit_to_length("x" * 610) == "x" * 610


def test_generate_summary_first_attempt(make_summary):
    good = make_summary(625)
    invoker = ScriptedInvoker(good)
    result = summary.generate_summary("[t] customer:\nhelp", invoke=invoker)
    assert result == summary.SummaryResult(text=good, attempts=1, within_range=True, model_id=MODEL)
    prompt = invoker.conversations[0][0]["content"]
    assert "[t] customer:\nhelp" in prompt
    assert "{case_annotation}" not in prompt


def test_generate_summary_corrective_retry(make_summary):
    good = make_summary(610)
    invoker = ScriptedInvoker("Too short.", good)
    result = summary.generate_summary("annotation", invoke=invoker)
    assert result.text == good
    assert result.attempts == 2
    retry_conversation = invoker.conversations[1]
    assert [message["role"] for message in retry_conversation] == ["user", "assistant", "user"]
    assert retry_conversation[1]["content"] == "Too short."
    assert "10 characters long" in retry_conversation[2]["content"]
    assert "between 600 and 650" in retry_conversation[2]["content"]


def test_generate_summary_cleans_markdown_answer(make_summary):
    good = make_summary(630)
    invoker = ScriptedInvoker(f"**Summary:**\n{good}\n\n(630 characters)")
    result = summary.generate_summary("annotation", invoke=invoker)
    assert result.text == good
    assert result.attempts == 1


def test_generate_summary_keeps_closest_attempt_and_records_metric(make_summary, emitted_metrics):
    invoker = ScriptedInvoker("", make_summary(560), make_summary(300))
    metrics = Metrics()
    result = summary.generate_summary("annotation", invoke=invoker, metrics=metrics)
    assert result.within_range is False
    assert result.attempts == summary.MAX_ATTEMPTS
    assert result.text == make_summary(560)
    assert invoker.conversations[1][1]["content"] == "(empty)"
    metrics.flush_metrics()
    assert emitted_metrics()["SummaryLengthOutOfRange"] == 1


def test_generate_summary_truncates_huge_annotations(make_summary):
    invoker = ScriptedInvoker(make_summary(625))
    summary.generate_summary("z" * (summary.MAX_ANNOTATION_CHARS + 1000), invoke=invoker)
    assert "[... conversation truncated ...]" in invoker.conversations[0][0]["content"]


def test_generate_summary_out_of_range_without_metrics():
    result = summary.generate_summary("annotation", invoke=ScriptedInvoker("a.", "b.", "c."))
    assert result.within_range is False
    assert result.text == "a."
