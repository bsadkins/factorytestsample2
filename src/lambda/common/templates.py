"""Prompt template loading and rendering.

Templates live in ``src/templates/`` and ship as a Lambda layer mounted at ``/opt/templates``.
"""

import functools
import json
import os
from pathlib import Path
from typing import Any

DEFAULT_TEMPLATES_DIR = "/opt/templates"

SUMMARY_TEMPLATE = "summary-template.txt"
RCA_TEMPLATE = "rca-template.txt"
LIFECYCLE_TEMPLATE = "lifecycle-template.txt"


def templates_dir() -> Path:
    """Return the directory that holds the prompt templates."""
    return Path(os.environ.get("TEMPLATES_DIR", DEFAULT_TEMPLATES_DIR))


@functools.cache
def _read(directory: str, name: str) -> str:
    return (Path(directory) / name).read_text(encoding="utf-8")


def load_template(name: str) -> str:
    """Return the text of template ``name``."""
    return _read(str(templates_dir()), name)


def render(template: str, **values: str) -> str:
    """Fill ``{placeholder}`` markers. Other braces (for example JSON examples) are left alone.

    Raises:
        KeyError: if a supplied placeholder does not appear in the template.
    """
    rendered = template
    for key, value in values.items():
        marker = "{" + key + "}"
        if marker not in rendered:
            raise KeyError(f"Placeholder {marker} not found in template")
        rendered = rendered.replace(marker, value)
    return rendered


def manifest() -> dict[str, Any]:
    """Return the template manifest (version and content hashes)."""
    data: dict[str, Any] = json.loads(load_template("manifest.json"))
    return data


def prompt_version() -> str:
    """Return the prompt version recorded on every processed case."""
    return str(manifest()["version"])


def clear_cache() -> None:
    """Clear the template cache (used by tests)."""
    _read.cache_clear()
