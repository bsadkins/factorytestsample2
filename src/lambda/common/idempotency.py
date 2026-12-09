"""Powertools idempotency and batch helpers for SQS-triggered functions."""

import functools
from collections.abc import Callable
from typing import Any

from aws_lambda_powertools.utilities.batch import BatchProcessor, EventType, process_partial_response
from aws_lambda_powertools.utilities.data_classes.sqs_event import SQSRecord
from aws_lambda_powertools.utilities.idempotency import (
    DynamoDBPersistenceLayer,
    IdempotencyConfig,
    idempotent_function,
)
from aws_lambda_powertools.utilities.typing import LambdaContext

from common.env import require_env

IDEMPOTENCY_TTL_SECONDS = 24 * 60 * 60


@functools.cache
def persistence_layer() -> DynamoDBPersistenceLayer:
    """Return the DynamoDB persistence layer for the table in ``IDEMPOTENCY_TABLE``."""
    return DynamoDBPersistenceLayer(table_name=require_env("IDEMPOTENCY_TABLE"))


def process_sqs_batch(
    event: dict[str, Any], context: LambdaContext, record_handler: Callable[[SQSRecord], Any]
) -> dict[str, Any]:
    """Process an SQS batch idempotently and report partial batch failures.

    The idempotency key is the message body, so a message published twice (with two different
    SQS message IDs) is processed once. Failed records are returned in ``batchItemFailures`` and
    are retried by SQS, then moved to the queue's DLQ after ``maxReceiveCount`` attempts.
    """
    config = IdempotencyConfig(event_key_jmespath="body", expires_after_seconds=IDEMPOTENCY_TTL_SECONDS)
    config.register_lambda_context(context)

    @idempotent_function(data_keyword_argument="record", config=config, persistence_store=persistence_layer())
    def handle(record: SQSRecord) -> Any:
        return record_handler(record)

    response: dict[str, Any] = process_partial_response(  # type: ignore[assignment]
        event=event,
        record_handler=lambda record: handle(record=record),
        processor=BatchProcessor(event_type=EventType.SQS),
        context=context,
    )
    return response


def reset() -> None:
    """Clear the cached persistence layer (used by tests)."""
    persistence_layer.cache_clear()
