"""Environment variable helpers."""

import os

from common.errors import ConfigurationError


def require_env(name: str) -> str:
    """Return the value of a required environment variable.

    Raises:
        ConfigurationError: if the variable is unset or empty.
    """
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigurationError(f"Environment variable {name} is required")
    return value


def int_env(name: str, default: int, *, minimum: int | None = None, maximum: int | None = None) -> int:
    """Return an integer environment variable, falling back to ``default`` when unset."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigurationError(f"Environment variable {name} must be an integer, got {raw!r}") from exc
    if minimum is not None and value < minimum:
        raise ConfigurationError(f"Environment variable {name} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise ConfigurationError(f"Environment variable {name} must be <= {maximum}")
    return value
