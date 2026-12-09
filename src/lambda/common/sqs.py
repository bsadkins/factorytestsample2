"""SQS helpers."""

import json
from collections.abc import Mapping, Sequence
from typing import Any

from common.aws import get_client

_MAX_BATCH = 10


def send_message(queue_url: str, body: Mapping[str, Any]) -> str:
    """Send one JSON message and return its message ID."""
    response = get_client("sqs").send_message(QueueUrl=queue_url, MessageBody=json.dumps(body, default=str))
    return str(response["MessageId"])


def send_messages_batch(queue_url: str, bodies: Sequence[Mapping[str, Any]], *, max_retries: int = 3) -> int:
    """Send JSON messages in batches of ten, retrying entries SQS reports as failed.

    Returns:
        The number of messages sent.

    Raises:
        RuntimeError: if entries still fail after ``max_retries`` attempts.
    """
    client = get_client("sqs")
    sent = 0
    for start in range(0, len(bodies), _MAX_BATCH):
        entries = [
            {"Id": str(index), "MessageBody": json.dumps(body, default=str)}
            for index, body in enumerate(bodies[start : start + _MAX_BATCH])
        ]
        for _ in range(max_retries):
            response = client.send_message_batch(QueueUrl=queue_url, Entries=entries)
            sent += len(response.get("Successful", []))
            failed_ids = {failure["Id"] for failure in response.get("Failed", [])}
            entries = [entry for entry in entries if entry["Id"] in failed_ids]
            if not entries:
                break
        if entries:
            raise RuntimeError(f"{len(entries)} SQS messages failed to send to {queue_url}")
    return sent
