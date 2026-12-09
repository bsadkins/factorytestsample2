import pytest

from common.json_extract import extract_first_json_object, strip_code_fences


def test_strip_code_fences():
    assert strip_code_fences('```json\n{"a": 1}\n```') == '{"a": 1}'
    assert strip_code_fences('```\n{"a": 1}```') == '{"a": 1}'
    assert strip_code_fences("plain") == "plain"


@pytest.mark.parametrize(
    "text",
    [
        '{"RCA_Category": "Throttling", "RCA_Reason": "Too many calls."}',
        '```json\n{"RCA_Category": "Throttling", "RCA_Reason": "Too many calls."}\n```',
        'Here is my answer:\n\n{"RCA_Category": "Throttling", "RCA_Reason": "Too many calls."}\n\nHope this helps!',
        'Sure. ```{"RCA_Category": "Throttling", "RCA_Reason": "Too many calls."}``` Done.',
    ],
)
def test_extract_from_noisy_output(text):
    assert extract_first_json_object(text) == {"RCA_Category": "Throttling", "RCA_Reason": "Too many calls."}


def test_braces_and_escaped_quotes_inside_strings_are_ignored():
    text = 'Result: {"reason": "uses {braces} and \\"quotes\\" and \\\\", "n": {"inner": [1, 2]}} trailing }'
    assert extract_first_json_object(text) == {"reason": 'uses {braces} and "quotes" and \\', "n": {"inner": [1, 2]}}


def test_first_complete_object_wins():
    assert extract_first_json_object('{"a": 1} {"b": 2}') == {"a": 1}


def test_skips_unparseable_candidate_and_takes_next_object():
    assert extract_first_json_object('Template: {category} then {"a": 1}') == {"a": 1}


@pytest.mark.parametrize(
    "text",
    [
        "",
        "no json here",
        '{"a": 1',
        "[1, 2, 3]",
        '{"a": 1,}',
    ],
)
def test_returns_none_when_no_object(text):
    assert extract_first_json_object(text) is None
