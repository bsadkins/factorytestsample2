import json

import boto3
import pytest
from botocore.exceptions import ClientError
from start_step_function import app

from common.errors import ValidationError

ACCOUNT = "222222222222"
STATE_MACHINE_ARN = "arn:aws:states:us-east-1:123456789012:stateMachine:CaseAnalysis-test"


@pytest.fixture
def state_machine(resources):
    client = boto3.client("stepfunctions", region_name="us-east-1")
    client.create_state_machine(
        name="CaseAnalysis-test",
        definition=json.dumps({"StartAt": "Done", "States": {"Done": {"Type": "Succeed"}}}),
        roleArn="arn:aws:iam::123456789012:role/case-analysis",
    )
    return client


def executions(client) -> list[dict]:
    return client.list_executions(stateMachineArn=STATE_MACHINE_ARN)["executions"]


def body(**overrides) -> dict:
    return {
        "accountId": ACCOUNT,
        "caseId": "case-222222222222-muen-2026-abc",
        "displayId": "17000000001",
        "runId": "20260101T000000Z",
        "attempt": 1,
        **overrides,
    }


def test_parse_summary_message_defaults():
    parsed = app.parse_summary_message({"accountId": ACCOUNT, "caseId": "c", "displayId": "1", "extra": "x"})
    assert parsed == {"accountId": ACCOUNT, "caseId": "c", "displayId": "1", "runId": "manual", "attempt": 1}


@pytest.mark.parametrize(
    "message",
    [
        None,
        "x",
        {"accountId": "1", "caseId": "c", "displayId": "1"},
        body(caseId=""),
        body(displayId=None),
        body(attempt=0),
    ],
)
def test_parse_summary_message_rejects_invalid(message):
    with pytest.raises(ValidationError):
        app.parse_summary_message(message)


def test_execution_name_is_deterministic_and_valid():
    message = app.parse_summary_message(body())
    assert app.execution_name(message) == f"{ACCOUNT}-17000000001-20260101T000000Z-a1"
    weird = app.execution_name({**message, "displayId": "a b/c:d" + "x" * 100, "attempt": 3})
    assert len(weird) == 80
    assert weird.startswith(f"{ACCOUNT}-a-b-c-d")
    assert set(weird) <= set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")


def test_handler_starts_one_execution_per_case(state_machine, sqs_event, lambda_context, emitted_metrics):
    event = sqs_event(body(), body(displayId="17000000002"))
    assert app.handler(event, lambda_context) == {"batchItemFailures": []}
    started = executions(state_machine)
    assert sorted(item["name"] for item in started) == [
        f"{ACCOUNT}-17000000001-20260101T000000Z-a1",
        f"{ACCOUNT}-17000000002-20260101T000000Z-a1",
    ]
    described = state_machine.describe_execution(executionArn=started[0]["executionArn"])
    assert json.loads(described["input"])["accountId"] == ACCOUNT
    assert emitted_metrics()["ExecutionsStarted"] == 2


def test_duplicate_messages_do_not_start_a_second_execution(state_machine, sqs_event, lambda_context):
    assert app.handler(sqs_event(body(), body()), lambda_context) == {"batchItemFailures": []}
    assert app.handler(sqs_event(body()), lambda_context) == {"batchItemFailures": []}
    assert len(executions(state_machine)) == 1


def test_execution_already_exists_is_treated_as_duplicate(state_machine, sqs_event, lambda_context, emitted_metrics):
    # A different body (so idempotency does not catch it) that maps to the same execution name.
    event = sqs_event(body(), body(caseId="case-222222222222-muen-2026-other"))
    assert app.handler(event, lambda_context) == {"batchItemFailures": []}
    assert len(executions(state_machine)) == 1
    metrics = emitted_metrics()
    assert metrics["ExecutionsStarted"] == 1
    assert metrics["DuplicateExecutions"] == 1


def test_redriven_message_starts_a_new_attempt(state_machine, sqs_event, lambda_context):
    app.handler(sqs_event(body()), lambda_context)
    app.handler(sqs_event(body(attempt=2, lastError={"error": "States.TaskFailed"})), lambda_context)
    assert sorted(item["name"][-2:] for item in executions(state_machine)) == ["a1", "a2"]


def test_start_execution_propagates_other_errors(stub_client):
    stub_client("stepfunctions").add_client_error("start_execution", service_error_code="StateMachineDoesNotExist")
    with pytest.raises(ClientError):
        app.start_execution(app.parse_summary_message(body()))


def test_invalid_messages_are_reported(state_machine, sqs_event, lambda_context):
    result = app.handler(sqs_event(body(), "not json", {"accountId": ACCOUNT}), lambda_context)
    assert result == {"batchItemFailures": [{"itemIdentifier": "message-1"}, {"itemIdentifier": "message-2"}]}
    assert len(executions(state_machine)) == 1
