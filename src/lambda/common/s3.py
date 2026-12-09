"""S3 helpers for the partitioned case layout.

Layout (raw and processed buckets)::

    account_number=<accountId>/case_number=<displayId>/data.json
    account_number=<accountId>/case_number=<displayId>/annotation.json   (raw only)
    account_number=<accountId>/case_number=<displayId>/failed.json       (raw only)
"""

import json
import re
from collections.abc import Iterable, Iterator
from typing import Any

from common.aws import get_client

CASE_KEY_PATTERN = re.compile(r"^account_number=(?P<account>\d{12})/case_number=(?P<case>[^/]+)/(?P<file>[^/]+)$")

DATA_FILE = "data.json"
ANNOTATION_FILE = "annotation.json"
FAILED_FILE = "failed.json"


def case_prefix(account_id: str, display_id: str) -> str:
    """Return the S3 prefix for one case."""
    return f"account_number={account_id}/case_number={display_id}/"


def case_key(account_id: str, display_id: str, filename: str = DATA_FILE) -> str:
    """Return the S3 key of a file inside a case folder."""
    return case_prefix(account_id, display_id) + filename


def read_json(bucket: str, key: str) -> Any:
    """Read and decode a JSON object from S3."""
    response = get_client("s3").get_object(Bucket=bucket, Key=key)
    return json.loads(response["Body"].read())


def write_json(bucket: str, key: str, data: Any) -> None:
    """Write ``data`` as single-line JSON (one record per object, as the OpenX SerDe expects)."""
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)
    get_client("s3").put_object(Bucket=bucket, Key=key, Body=body.encode("utf-8"), ContentType="application/json")


def object_exists(bucket: str, key: str) -> bool:
    """Return ``True`` if ``key`` exists in ``bucket``."""
    client = get_client("s3")
    try:
        client.head_object(Bucket=bucket, Key=key)
    except client.exceptions.ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
            return False
        raise
    return True


def delete_keys(bucket: str, keys: Iterable[str]) -> list[str]:
    """Delete keys in batches of 1,000. Returns the keys that failed to delete."""
    client = get_client("s3")
    pending = list(keys)
    failed: list[str] = []
    for start in range(0, len(pending), 1000):
        chunk = pending[start : start + 1000]
        response = client.delete_objects(Bucket=bucket, Delete={"Objects": [{"Key": k} for k in chunk], "Quiet": True})
        failed.extend(error["Key"] for error in response.get("Errors", []))
    return failed


def iter_objects(bucket: str, prefix: str = "") -> Iterator[dict[str, Any]]:
    """Yield every object summary under ``prefix``."""
    paginator = get_client("s3").get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        yield from page.get("Contents", [])


def list_case_numbers(bucket: str, account_id: str) -> set[str]:
    """Return every ``case_number`` folder that exists for ``account_id`` in ``bucket``.

    Uses delimiter listing, so the cost is one request per 1,000 cases rather than one per case.
    """
    prefix = f"account_number={account_id}/"
    paginator = get_client("s3").get_paginator("list_objects_v2")
    found: set[str] = set()
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix, Delimiter="/"):
        for common_prefix in page.get("CommonPrefixes", []):
            folder = common_prefix["Prefix"][len(prefix) :].rstrip("/")
            if folder.startswith("case_number="):
                found.add(folder[len("case_number=") :])
    return found


def get_existing_cases_batch(bucket: str, account_id: str, display_ids: Iterable[str]) -> set[str]:
    """Return the subset of ``display_ids`` that already have a folder in ``bucket``."""
    wanted = set(display_ids)
    if not wanted:
        return set()
    return wanted & list_case_numbers(bucket, account_id)
