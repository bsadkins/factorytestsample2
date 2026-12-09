"""Static checks on the prompt templates and their manifest."""

import hashlib
import json
import re
from pathlib import Path

import pytest

from common import templates
from common.categories import LIFECYCLE_CATEGORIES, RCA_CATEGORIES, UNCLASSIFIED
from common.classification import LIFECYCLE_SPEC, RCA_SPEC, build_prompt

TEMPLATES_DIR = Path(__file__).resolve().parents[2] / "src" / "templates"
TEMPLATE_PLACEHOLDERS = {
    templates.SUMMARY_TEMPLATE: {"case_annotation"},
    templates.RCA_TEMPLATE: {"categories", "summary"},
    templates.LIFECYCLE_TEMPLATE: {"categories", "summary"},
}
CLASSIFICATION_SPECS = {templates.RCA_TEMPLATE: RCA_SPEC, templates.LIFECYCLE_TEMPLATE: LIFECYCLE_SPEC}
PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")


def read(name: str) -> str:
    return (TEMPLATES_DIR / name).read_text(encoding="utf-8")


def expected_manifest_hashes() -> dict[str, str]:
    return {
        name: hashlib.sha256((TEMPLATES_DIR / name).read_bytes()).hexdigest()
        for name in sorted(path.name for path in TEMPLATES_DIR.glob("*.txt"))
    }


def test_every_template_exists_and_nothing_else_ships():
    shipped = {path.name for path in TEMPLATES_DIR.iterdir() if path.is_file()}
    assert shipped == {*TEMPLATE_PLACEHOLDERS, "manifest.json"}


@pytest.mark.parametrize("name", sorted(TEMPLATE_PLACEHOLDERS))
def test_template_placeholders(name):
    text = read(name)
    found = PLACEHOLDER.findall(text)
    assert set(found) == TEMPLATE_PLACEHOLDERS[name]
    for placeholder in TEMPLATE_PLACEHOLDERS[name]:
        assert found.count(placeholder) == 1, f"{{{placeholder}}} must appear exactly once in {name}"


def test_summary_template_instructions():
    text = read(templates.SUMMARY_TEMPLATE)
    assert "expert AWS Support Engineer" in text
    assert "4 to 6" in text
    assert "between 600 and 650 characters" in text
    assert "Return only the summary prose." in text
    for forbidden in ("headers", "character counts", "markdown", "alternative versions", "preamble"):
        assert forbidden in text


@pytest.mark.parametrize("name", [templates.RCA_TEMPLATE, templates.LIFECYCLE_TEMPLATE])
def test_classification_templates_do_not_hard_code_categories(name):
    """Category names come only from ``common/categories.py`` through ``{categories}``."""
    text = read(name)
    spec = CLASSIFICATION_SPECS[name]
    for category in spec.categories:
        assert f"- {category}:" not in text, f"{category} is hard-coded in {name}"
    assert "exactly one" in text
    assert "single JSON object" in text
    assert f'"{spec.category_key}"' in text
    assert f'"{spec.reason_key}"' in text


@pytest.mark.parametrize("name", [templates.RCA_TEMPLATE, templates.LIFECYCLE_TEMPLATE])
def test_rendered_classification_prompt_lists_every_category_exactly_once(name):
    spec = CLASSIFICATION_SPECS[name]
    prompt = build_prompt("A fictional case summary.", spec)
    listed = re.findall(r"^- (.+?): ", prompt, flags=re.MULTILINE)
    assert listed == list(spec.categories)
    for category, definition in spec.categories.items():
        assert prompt.count(f"- {category}: {definition}") == 1
    assert UNCLASSIFIED not in listed
    assert not PLACEHOLDER.search(prompt.replace("<category name>", ""))


def test_category_counts():
    assert len(RCA_CATEGORIES) == 16
    assert len(LIFECYCLE_CATEGORIES) == 20


def test_manifest_hashes_match_templates():
    """A template edit must come with a manifest update and a version bump."""
    manifest = json.loads(read("manifest.json"))
    expected = expected_manifest_hashes()
    assert manifest["sha256"] == expected, (
        "src/templates/manifest.json is out of date. Bump 'version' and set 'sha256' to:\n"
        + json.dumps(expected, indent=2)
    )


def test_manifest_version_is_semver_and_used_as_prompt_version():
    manifest = json.loads(read("manifest.json"))
    assert re.fullmatch(r"\d+\.\d+\.\d+", manifest["version"])
    assert templates.prompt_version() == manifest["version"]
