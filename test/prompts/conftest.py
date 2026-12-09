"""Fixtures for the prompt regression tests.

The offline tests replay canned model outputs through the production parsing code. The live tests
(marked ``bedrock``) call Amazon Bedrock and run only when ``RUN_BEDROCK_TESTS=1``.
"""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_DIR = REPO_ROOT / "src" / "templates"
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
FIXTURE_IDS = sorted(path.name for path in FIXTURES_DIR.iterdir() if (path / "annotation.json").is_file())


def load_fixture(fixture_id: str) -> dict[str, Any]:
    folder = FIXTURES_DIR / fixture_id
    return {
        "id": fixture_id,
        **json.loads((folder / "annotation.json").read_text(encoding="utf-8")),
        "canned": json.loads((folder / "canned_outputs.json").read_text(encoding="utf-8")),
    }


@pytest.fixture(autouse=True)
def shipped_templates(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Point the template loader at ``src/templates`` and start each test with a cold cache."""
    from common import templates

    monkeypatch.setenv("TEMPLATES_DIR", str(TEMPLATES_DIR))
    templates.clear_cache()
    yield
    templates.clear_cache()


@pytest.fixture(params=FIXTURE_IDS)
def case_fixture(request: pytest.FixtureRequest) -> dict[str, Any]:
    """Each fictional case with its canned outputs."""
    return load_fixture(request.param)
