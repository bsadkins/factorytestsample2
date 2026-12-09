import json

import boto3
import pytest
from aws_lambda_powertools.utilities.batch.exceptions import BatchProcessingError

from common import idempotency
from common.errors import ConfigurationError


def test_persistence_layer_requires_table(monkeypatch):
    monkeypatch.delenv("IDEMPOTENCY_TABLE")
    with pytest.raises(ConfigurationError):
        idempotency.persistence_layer()


def test_duplicate_bodies_are_processed_once(resources, sqs_event, lambda_context):
    seen: list[dict] = []

    def handle(record):
        seen.append(record.json_body)
        return {"n": record.json_body["n"]}

    event = sqs_event({"n": 1}, {"n": 2}, {"n": 1})
    result = idempotency.process_sqs_batch(event, lambda_context, handle)
    assert result == {"batchItemFailures": []}
    assert seen == [{"n": 1}, {"n": 2}]

    again = idempotency.process_sqs_batch(sqs_event({"n": 2}), lambda_context, handle)
    assert again == {"batchItemFailures": []}
    assert len(seen) == 2

    items = boto3.client("dynamodb", region_name="us-east-1").scan(TableName="test-idempotency")["Items"]
    assert len(items) == 2
    assert {item["status"]["S"] for item in items} == {"COMPLETED"}
    assert all(json.loads(item["data"]["S"])["n"] in {1, 2} for item in items)


def test_failed_records_are_reported_and_retried(resources, sqs_event, lambda_context):
    calls: list[int] = []

    def handle(record):
        calls.append(record.json_body["n"])
        if record.json_body["n"] == 2:
            raise RuntimeError("boom")
        return {}

    event = sqs_event({"n": 1}, {"n": 2}, {"n": 3})
    assert idempotency.process_sqs_batch(event, lambda_context, handle) == {
        "batchItemFailures": [{"itemIdentifier": "message-1"}]
    }
    # The failed record's idempotency entry is removed, so a redelivery runs it again. When every
    # record in a batch fails, Powertools raises so that Lambda reports the whole batch as failed.
    with pytest.raises(BatchProcessingError):
        idempotency.process_sqs_batch(sqs_event({"n": 2}), lambda_context, handle)
    assert calls == [1, 2, 3, 2]
