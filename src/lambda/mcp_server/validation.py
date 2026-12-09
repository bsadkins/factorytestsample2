"""Minimal JSON Schema validation for MCP tool arguments.

Supports the subset the tool schemas use: ``type`` (string, integer, boolean, object), ``enum``,
``pattern``, ``minLength``/``maxLength``, ``minimum``/``maximum``, ``required``,
``additionalProperties: false`` and ``default``.
"""

import re
from collections.abc import Mapping
from typing import Any


class InvalidArgumentsError(ValueError):
    """Tool arguments do not match the tool's input schema."""


def _check(name: str, value: Any, schema: Mapping[str, Any]) -> Any:
    expected = schema.get("type")
    if expected == "string":
        if not isinstance(value, str):
            raise InvalidArgumentsError(f"{name} must be a string")
        if len(value) < schema.get("minLength", 0):
            raise InvalidArgumentsError(f"{name} must be at least {schema['minLength']} characters")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise InvalidArgumentsError(f"{name} must be at most {schema['maxLength']} characters")
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            raise InvalidArgumentsError(f"{name} has an invalid format")
    elif expected == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise InvalidArgumentsError(f"{name} must be an integer")
        if "minimum" in schema and value < schema["minimum"]:
            raise InvalidArgumentsError(f"{name} must be >= {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise InvalidArgumentsError(f"{name} must be <= {schema['maximum']}")
    elif expected == "boolean" and not isinstance(value, bool):
        raise InvalidArgumentsError(f"{name} must be a boolean")
    if "enum" in schema and value not in schema["enum"]:
        raise InvalidArgumentsError(f"{name} must be one of: {', '.join(map(str, schema['enum']))}")
    return value


def validate_arguments(arguments: Any, schema: Mapping[str, Any]) -> dict[str, Any]:
    """Validate ``arguments`` against ``schema`` and return them with defaults applied."""
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise InvalidArgumentsError("arguments must be an object")
    properties: Mapping[str, Any] = schema.get("properties", {})
    if schema.get("additionalProperties") is False:
        unknown = set(arguments) - set(properties)
        if unknown:
            raise InvalidArgumentsError(f"Unknown argument(s): {', '.join(sorted(unknown))}")
    missing = [name for name in schema.get("required", []) if name not in arguments]
    if missing:
        raise InvalidArgumentsError(f"Missing required argument(s): {', '.join(missing)}")
    result: dict[str, Any] = {}
    for name, prop in properties.items():
        if name in arguments:
            result[name] = _check(name, arguments[name], prop)
        elif "default" in prop:
            result[name] = prop["default"]
    return result
