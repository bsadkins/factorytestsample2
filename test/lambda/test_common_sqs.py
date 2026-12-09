import json
from datetime import date

import pytest

from common import sqs


def test_send_message(resources):
    url = resources.queues["SUMMARY_QUEUE_URL"]
    message_id = sqs.send_message(url, {"caseId": "case-1", "when": date(2026, 1, 2)})
    assert message_id
    assert resources.messages("SUMMARY_QUEUE_URL") == [{"caseId": "case-1", "when": "2026-01-02"}]


def test_send_messages_batch_splits_into_tens(resources):
    url = resources.queues["ACTIVE_ACCOUNTS_QUEUE_URL"]
    bodies = [{"accountId": f"{index:012d}"} for index in range(25)]
    assert sqs.send_messages_batch(url, bodies) == 25
    received = resources.messages("ACTIVE_ACCOUNTS_QUEUE_URL")
    assert sorted(item["accountId"] for item in received) == [body["accountId"] for body in bodies]
    assert sqs.send_messages_batch(url, []) == 0


def test_send_messages_batch_retries_failed_entries(stub_client):
    stubber = stub_client("sqs")
    url = "https://sqs.us-east-1.amazonaws.com/123456789012/q"
    bodies = [{"n": 0}, {"n": 1}]
    stubber.add_response(
        "send_message_batch",
        {
            "Successful": [{"Id": "0", "MessageId": "m0", "MD5OfMessageBody": "x"}],
            "Failed": [{"Id": "1", "SenderFault": False, "Code": "InternalError"}],
        },
        {
            "QueueUrl": url,
            "Entries": [
                {"Id": "0", "MessageBody": json.dumps({"n": 0})},
                {"Id": "1", "MessageBody": json.dumps({"n": 1})},
            ],
        },
    )
    stubber.add_response(
        "send_message_batch",
        {"Successful": [{"Id": "1", "MessageId": "m1", "MD5OfMessageBody": "x"}], "Failed": []},
        {"QueueUrl": url, "Entries": [{"Id": "1", "MessageBody": json.dumps({"n": 1})}]},
    )
    assert sqs.send_messages_batch(url, bodies) == 2
    stubber.assert_no_pending_responses()


def test_send_messages_batch_raises_when_entries_keep_failing(stub_client):
    stubber = stub_client("sqs")
    failure = {"Successful": [], "Failed": [{"Id": "0", "SenderFault": False, "Code": "InternalError"}]}
    for _ in range(2):
        stubber.add_response("send_message_batch", failure)
    with pytest.raises(RuntimeError, match="1 SQS messages failed"):
        sqs.send_messages_batch("https://sqs.us-east-1.amazonaws.com/123456789012/q", [{"n": 0}], max_retries=2)
