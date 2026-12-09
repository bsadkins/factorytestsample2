"""Live prompt regression tests against Amazon Bedrock.

Run with ``npm run test:prompts:live`` (``RUN_BEDROCK_TESTS=1 python3 -m pytest test/prompts -m bedrock
--no-cov``). They use the configured model (``BEDROCK_MODEL_ID``, default Claude Haiku 4.5), the
shipped templates and AWS credentials from the environment, and are skipped otherwise.
"""

import os
import re

import pytest

from common import bedrock
from common.categories import UNCLASSIFIED
from common.classification import LIFECYCLE_SPEC, RCA_SPEC, classify
from common.summary import SUMMARY_MAX_CHARS, SUMMARY_MIN_CHARS, generate_summary

pytestmark = [
    pytest.mark.bedrock,
    pytest.mark.skipif(os.environ.get("RUN_BEDROCK_TESTS") != "1", reason="set RUN_BEDROCK_TESTS=1 to call Bedrock"),
]


@pytest.fixture(autouse=True)
def real_bedrock_client():
    bedrock.set_client(None)
    yield
    bedrock.set_client(None)


def test_summary_classification_pipeline(case_fixture):
    summary = generate_summary(case_fixture["annotation"]["annotationText"])
    assert summary.model_id == bedrock.configured_model_id()
    assert summary.within_range, f"{len(summary.text)} characters after {summary.attempts} attempts: {summary.text}"
    text = summary.text
    assert SUMMARY_MIN_CHARS <= len(text) <= SUMMARY_MAX_CHARS
    assert "\n" not in text
    assert not re.search(r"(\*\*|__|`|#)", text)
    assert not re.search(r"\d+\s*(characters|chars)\b", text, flags=re.IGNORECASE)
    assert not re.search(r"(?i)^(here is|here's|summary\s*:)", text)

    for spec in (RCA_SPEC, LIFECYCLE_SPEC):
        result = classify(text, spec)
        assert result.category != UNCLASSIFIED, f"{spec.label}: {result.reason}"
        assert result.category in spec.categories
        assert result.reason
        assert result.attempts == 1, f"{spec.label} needed a corrective retry"
