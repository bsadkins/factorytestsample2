"""AWS client helpers: cached clients, retry with backoff and cross-account role assumption."""

import functools
import os
import random
import re
import time
from collections.abc import Callable
from typing import Any, TypeVar

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from common.errors import MemberRoleUnavailableError

T = TypeVar("T")

DEFAULT_CONFIG = Config(retries={"max_attempts": 5, "mode": "standard"}, connect_timeout=5, read_timeout=60)

RETRYABLE_ERROR_CODES = frozenset(
    {
        "Throttling",
        "ThrottlingException",
        "ThrottledException",
        "TooManyRequestsException",
        "RequestLimitExceeded",
        "ServiceUnavailable",
        "ServiceUnavailableException",
        "InternalError",
        "InternalFailure",
        "InternalServerError",
        "SlowDown",
    }
)

_ACCESS_DENIED_CODES = frozenset({"AccessDenied", "AccessDeniedException", "InvalidClientTokenId"})
_SESSION_NAME_INVALID = re.compile(r"[^\w+=,.@-]")

_clients: dict[tuple[str, str | None], Any] = {}


def get_client(service: str, region: str | None = None) -> Any:
    """Return a cached boto3 client for ``service`` in ``region`` (default: the function's Region)."""
    key = (service, region)
    if key not in _clients:
        _clients[key] = boto3.session.Session().client(service, region_name=region, config=DEFAULT_CONFIG)
    return _clients[key]


def reset_clients() -> None:
    """Drop cached clients. Used by tests so each test gets clients bound to its mocks."""
    _clients.clear()


def error_code(exc: BaseException) -> str:
    """Return the AWS error code of a ``ClientError``, or an empty string."""
    if isinstance(exc, ClientError):
        return str(exc.response.get("Error", {}).get("Code", ""))
    return ""


def retry_with_backoff(
    *,
    max_attempts: int = 5,
    base_delay: float = 0.5,
    max_delay: float = 20.0,
    retry_codes: frozenset[str] = RETRYABLE_ERROR_CODES,
    retry_exceptions: tuple[type[BaseException], ...] = (),
    sleep: Callable[[float], None] = time.sleep,
) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """Retry a function on throttling and transient AWS errors with full-jitter exponential backoff.

    Args:
        max_attempts: total attempts including the first call.
        base_delay: initial delay in seconds.
        max_delay: upper bound for a single delay in seconds.
        retry_codes: AWS error codes that trigger a retry.
        retry_exceptions: extra exception types that trigger a retry.
        sleep: injectable sleep function (tests pass a no-op).
    """

    def decorator(func: Callable[..., T]) -> Callable[..., T]:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> T:
            attempt = 1
            while True:
                try:
                    return func(*args, **kwargs)
                except Exception as exc:
                    retryable = isinstance(exc, retry_exceptions) or error_code(exc) in retry_codes
                    if not retryable or attempt >= max_attempts:
                        raise
                    # Jitter only spreads retries out; it is not security-sensitive.
                    delay = random.uniform(0, min(max_delay, base_delay * 2 ** (attempt - 1)))  # noqa: S311
                    sleep(delay)
                    attempt += 1

        return wrapper

    return decorator


def partition_for_region(region: str) -> str:
    """Return the AWS partition (``aws``, ``aws-cn``, ``aws-us-gov``) for a Region."""
    return boto3.session.Session().get_partition_for_region(region)


def assume_role(
    account_id: str,
    role_name: str,
    session_name: str,
    *,
    duration_seconds: int = 900,
) -> boto3.session.Session:
    """Assume ``role_name`` in ``account_id`` and return a boto3 session using its credentials.

    Raises:
        MemberRoleUnavailableError: when the role is missing or the trust policy rejects the caller.
    """
    region = os.environ.get("AWS_REGION", "us-east-1")
    role_arn = f"arn:{partition_for_region(region)}:iam::{account_id}:role/{role_name}"
    safe_session = _SESSION_NAME_INVALID.sub("-", session_name)[:64]
    try:
        response = get_client("sts").assume_role(
            RoleArn=role_arn, RoleSessionName=safe_session, DurationSeconds=duration_seconds
        )
    except ClientError as exc:
        if error_code(exc) in _ACCESS_DENIED_CODES:
            raise MemberRoleUnavailableError(f"Cannot assume {role_arn}: {exc}") from exc
        raise
    credentials = response["Credentials"]
    return boto3.session.Session(
        aws_access_key_id=credentials["AccessKeyId"],
        aws_secret_access_key=credentials["SecretAccessKey"],
        aws_session_token=credentials["SessionToken"],
        region_name=region,
    )
