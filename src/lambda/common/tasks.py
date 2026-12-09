"""Input validation shared by the Step Functions task functions."""

import re
from typing import Any

from common.errors import ValidationError

_ACCOUNT_ID = re.compile(r"^\d{12}$")
_DISPLAY_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def require_case_keys(event: Any) -> tuple[str, str]:
    """Return ``(accountId, displayId)`` from a state machine payload, validating both."""
    if not isinstance(event, dict):
        raise ValidationError("Task input must be an object")
    account_id = str(event.get("accountId", ""))
    display_id = str(event.get("displayId", ""))
    if not _ACCOUNT_ID.match(account_id) or not _DISPLAY_ID.match(display_id):
        raise ValidationError(f"Invalid case keys: accountId={account_id!r} displayId={display_id!r}")
    return account_id, display_id


def require_summary(event: Any) -> str:
    """Return the non-empty ``summary`` string from a classification task payload."""
    summary = event.get("summary") if isinstance(event, dict) else None
    if not isinstance(summary, str) or not summary.strip():
        raise ValidationError("Task input must include a non-empty summary")
    return summary
