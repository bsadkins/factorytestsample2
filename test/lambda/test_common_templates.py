import hashlib
import json

import pytest

from common import templates


def test_templates_dir_defaults_to_layer_path(monkeypatch):
    monkeypatch.delenv("TEMPLATES_DIR", raising=False)
    assert str(templates.templates_dir()) == "/opt/templates"


def test_load_template_reads_configured_dir():
    text = templates.load_template(templates.SUMMARY_TEMPLATE)
    assert "{case_annotation}" in text


def test_load_template_is_cached_per_directory(tmp_path, monkeypatch):
    (tmp_path / "t.txt").write_text("first", encoding="utf-8")
    monkeypatch.setenv("TEMPLATES_DIR", str(tmp_path))
    assert templates.load_template("t.txt") == "first"
    (tmp_path / "t.txt").write_text("second", encoding="utf-8")
    assert templates.load_template("t.txt") == "first"
    templates.clear_cache()
    assert templates.load_template("t.txt") == "second"


def test_render_fills_placeholders_and_leaves_other_braces():
    template = 'Data: {summary}\nReturn {"RCA_Category": "<name>"}'
    assert templates.render(template, summary="S") == 'Data: S\nReturn {"RCA_Category": "<name>"}'


def test_render_rejects_unknown_placeholder():
    with pytest.raises(KeyError, match="missing"):
        templates.render("Hello {name}", missing="x")


def test_manifest_and_prompt_version(tmp_path, monkeypatch):
    payload = {"version": "9.9.9", "sha256": {}}
    (tmp_path / "manifest.json").write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("TEMPLATES_DIR", str(tmp_path))
    assert templates.manifest() == payload
    assert templates.prompt_version() == "9.9.9"


def test_shipped_manifest_version_is_set():
    version = templates.prompt_version()
    assert version
    data = templates.manifest()
    for name in (templates.SUMMARY_TEMPLATE, templates.RCA_TEMPLATE, templates.LIFECYCLE_TEMPLATE):
        digest = hashlib.sha256(templates.load_template(name).encode("utf-8")).hexdigest()
        assert data["sha256"][name] == digest
