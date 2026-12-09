import pytest

from common.env import int_env, require_env
from common.errors import ConfigurationError


def test_require_env_returns_stripped_value(monkeypatch):
    monkeypatch.setenv("SOME_VALUE", "  abc  ")
    assert require_env("SOME_VALUE") == "abc"


@pytest.mark.parametrize("value", [None, "", "   "])
def test_require_env_rejects_missing_or_blank(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("SOME_VALUE", raising=False)
    else:
        monkeypatch.setenv("SOME_VALUE", value)
    with pytest.raises(ConfigurationError, match="SOME_VALUE"):
        require_env("SOME_VALUE")


def test_int_env_default_and_value(monkeypatch):
    monkeypatch.delenv("SOME_INT", raising=False)
    assert int_env("SOME_INT", 7) == 7
    monkeypatch.setenv("SOME_INT", " ")
    assert int_env("SOME_INT", 7) == 7
    monkeypatch.setenv("SOME_INT", "12")
    assert int_env("SOME_INT", 7, minimum=1, maximum=12) == 12


@pytest.mark.parametrize(
    ("value", "message"),
    [("abc", "must be an integer"), ("0", ">= 1"), ("13", "<= 12")],
)
def test_int_env_rejects_invalid_values(monkeypatch, value, message):
    monkeypatch.setenv("SOME_INT", value)
    with pytest.raises(ConfigurationError, match=message):
        int_env("SOME_INT", 7, minimum=1, maximum=12)
