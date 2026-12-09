import pytest
from mcp_server.validation import InvalidArgumentsError, validate_arguments

SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "minLength": 2, "maxLength": 5, "pattern": r"[a-z]+"},
        "count": {"type": "integer", "minimum": 1, "maximum": 10, "default": 3},
        "flag": {"type": "boolean", "default": False},
        "colour": {"type": "string", "enum": ["red", "blue"]},
        "free": {"description": "no type"},
    },
    "required": ["name"],
    "additionalProperties": False,
}


def test_defaults_are_applied():
    assert validate_arguments({"name": "abc"}, SCHEMA) == {"name": "abc", "count": 3, "flag": False}


def test_valid_arguments_pass_through():
    arguments = {"name": "ab", "count": 10, "flag": True, "colour": "blue", "free": [1]}
    assert validate_arguments(arguments, SCHEMA) == arguments


def test_none_means_no_arguments():
    assert validate_arguments(None, {"type": "object", "properties": {"a": {"default": 1}}}) == {"a": 1}


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ([], "arguments must be an object"),
        ("x", "arguments must be an object"),
        ({}, "Missing required argument"),
        ({"name": "abc", "extra": 1}, "Unknown argument"),
        ({"name": 5}, "name must be a string"),
        ({"name": "a"}, "at least 2"),
        ({"name": "abcdef"}, "at most 5"),
        ({"name": "AB1"}, "invalid format"),
        ({"name": "abc", "count": "3"}, "count must be an integer"),
        ({"name": "abc", "count": True}, "count must be an integer"),
        ({"name": "abc", "count": 0}, ">= 1"),
        ({"name": "abc", "count": 11}, "<= 10"),
        ({"name": "abc", "flag": "yes"}, "flag must be a boolean"),
        ({"name": "abc", "colour": "green"}, "must be one of: red, blue"),
    ],
)
def test_invalid_arguments(arguments, message):
    with pytest.raises(InvalidArgumentsError, match=message):
        validate_arguments(arguments, SCHEMA)


def test_extra_properties_allowed_when_schema_permits():
    schema = {"type": "object", "properties": {}}
    assert validate_arguments({"anything": 1}, schema) == {}
