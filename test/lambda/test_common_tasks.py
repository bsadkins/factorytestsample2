import pytest

from common.errors import ValidationError
from common.tasks import require_case_keys, require_summary


def test_require_case_keys():
    assert require_case_keys({"accountId": "222222222222", "displayId": "17000000001"}) == (
        "222222222222",
        "17000000001",
    )


@pytest.mark.parametrize(
    "event",
    [
        None,
        [],
        {},
        {"accountId": "2222", "displayId": "1"},
        {"accountId": "222222222222", "displayId": "../etc"},
        {"accountId": "222222222222", "displayId": ""},
    ],
)
def test_require_case_keys_rejects_invalid_input(event):
    with pytest.raises(ValidationError):
        require_case_keys(event)


def test_require_summary():
    assert require_summary({"summary": "text"}) == "text"
    for event in (None, {}, {"summary": "  "}, {"summary": 5}):
        with pytest.raises(ValidationError):
            require_summary(event)
