import pytest
from account_reader import app

from common.errors import ValidationError

BUCKET = "test-account-list"
KEY = "runs/20260101T000000Z/accounts.json"
DOCUMENT = {
    "runId": "20260101T000000Z",
    "accounts": [{"accountId": f"{300000000000 + index}", "accountName": f"Account {index}"} for index in range(12)],
}


def test_extract_objects_from_eventbridge_and_s3_notifications():
    assert app.extract_objects({"detail": {"bucket": {"name": "b"}, "object": {"key": "runs/x/accounts.json"}}}) == [
        ("b", "runs/x/accounts.json")
    ]
    notification = {
        "Records": [
            {"s3": {"bucket": {"name": "b"}, "object": {"key": "runs/2026+01/accounts%3D.json"}}},
        ]
    }
    assert app.extract_objects(notification) == [("b", "runs/2026 01/accounts=.json")]
    assert app.extract_objects({}) == []


def test_build_messages():
    messages = app.build_messages({"runId": "r1", "accounts": [{"accountId": "222222222222"}]})
    assert messages == [{"accountId": "222222222222", "accountName": "", "runId": "r1"}]
    assert app.build_messages({"runId": "r1"}) == []


@pytest.mark.parametrize(
    "document",
    [
        {"accounts": []},
        {"runId": "", "accounts": []},
        {"runId": "r1", "accounts": [{"accountId": "12345"}]},
        {"runId": "r1", "accounts": [{"accountName": "no id"}]},
    ],
)
def test_build_messages_rejects_invalid_documents(document):
    with pytest.raises(ValidationError):
        app.build_messages(document)


def test_handler_queues_one_message_per_account(resources, lambda_context, emitted_metrics):
    resources.put_json(BUCKET, KEY, DOCUMENT)
    event = {"detail": {"bucket": {"name": BUCKET}, "object": {"key": KEY}}}
    assert app.handler(event, lambda_context) == {"queued": 12}
    messages = resources.messages("ACTIVE_ACCOUNTS_QUEUE_URL")
    assert sorted(messages, key=lambda item: item["accountId"]) == [
        {**account, "runId": "20260101T000000Z"} for account in DOCUMENT["accounts"]
    ]
    metrics = emitted_metrics()
    assert metrics["AccountsQueued"] == 12
    assert metrics["DailyRunHeartbeat"] == 1


def test_handler_ignores_other_objects(resources, lambda_context, emitted_metrics):
    event = {"Records": [{"s3": {"bucket": {"name": BUCKET}, "object": {"key": "runs/x/other.json"}}}]}
    assert app.handler(event, lambda_context) == {"queued": 0}
    assert resources.messages("ACTIVE_ACCOUNTS_QUEUE_URL") == []
    assert emitted_metrics()["DailyRunHeartbeat"] == 1


def test_handler_fails_on_invalid_account_list(resources, lambda_context):
    resources.put_json(BUCKET, KEY, {"runId": "r", "accounts": [{"accountId": "bad"}]})
    with pytest.raises(ValidationError):
        app.handler({"detail": {"bucket": {"name": BUCKET}, "object": {"key": KEY}}}, lambda_context)
    assert resources.messages("ACTIVE_ACCOUNTS_QUEUE_URL") == []
