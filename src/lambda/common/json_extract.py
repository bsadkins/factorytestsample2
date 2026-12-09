"""Defensive extraction of JSON objects from model output."""

import json
import re
from typing import Any

_FENCE = re.compile(r"```[a-zA-Z0-9_-]*\s*\n?|```")


def strip_code_fences(text: str) -> str:
    """Remove markdown code fences such as ```json ... ```."""
    return _FENCE.sub("", text).strip()


def _scan_object(text: str, start: int) -> int | None:
    """Return the index just past the object starting at ``start``, using brace counting.

    Braces inside JSON strings (including escaped quotes) are ignored.
    """
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index + 1
    return None


def extract_first_json_object(text: str) -> dict[str, Any] | None:
    """Return the first complete, parseable JSON object in ``text``, or ``None``.

    Steps: strip code fences, find each ``{``, take the balanced span by brace counting and try to
    parse it. Prose before or after the object is ignored.
    """
    if not text:
        return None
    cleaned = strip_code_fences(text)
    position = cleaned.find("{")
    while position != -1:
        end = _scan_object(cleaned, position)
        if end is None:
            return None
        try:
            parsed = json.loads(cleaned[position:end])
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            return parsed
        position = cleaned.find("{", position + 1)
    return None
