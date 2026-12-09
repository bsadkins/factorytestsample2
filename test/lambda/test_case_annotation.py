import pytest
from aws_lambda_powertools.utilities.batch.exceptions import BatchProcessingError
from case_annotation import app

from common.errors import ValidationError
from common.s3 import case_key

ACCOUNT = "222222222222"
RAW = "test-case-raw"
CASE_ID = "case-222222222222-muen-2026-abc"


def message(display_id: str = "17000000001", **extra) -> dict:
    return {
        "accountId": ACCOUNT,
        "accountName": "Workloads",
        "caseId": CASE_ID,
        "displayId": display_id,
        "runId": "20260101T000000Z",
        **extra,
    }


def communication(time_created: str, body: str, submitted_by: str = "ops@example.com") -> dict:
    return {"caseId": CASE_ID, "body": body, "submittedBy": submitted_by, "timeCreated": time_created}


def test_parse_case_message():
    parsed = app.parse_case_message({"accountId": ACCOUNT, "caseId": "c", "displayId": "1"})
    assert parsed == {"accountId": ACCOUNT, "accountName": "", "caseId": "c", "displayId": "1", "runId": "manual"}


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        {"accountId": "1", "caseId": "c", "displayId": "1"},
        {"accountId": ACCOUNT, "caseId": "", "displayId": "1"},
        {"accountId": ACCOUNT, "caseId": "c", "displayId": "../../x"},
    ],
)
def test_parse_case_message_rejects_invalid(body):
    with pytest.raises(ValidationError):
        app.parse_case_message(body)


def test_handler_stores_full_paginated_conversation(resources, support, sqs_event, lambda_context, emitted_metrics):
    stub = support(app)
    stub.stubber.add_response(
        "describe_communications",
        {
            "communications": [
                communication("2026-01-02T10:00:00Z", "Please raise the health check grace period.", "AWS"),
                communication("2026-01-02T11:00:00Z", "That fixed it, thanks."),
            ],
            "nextToken": "n1",
        },
        {"caseId": CASE_ID, "maxResults": 100},
    )
    stub.stubber.add_response(
        "describe_communications",
        {"communications": [communication("2026-01-02T09:00:00Z", "Our ALB returns 504 errors.")]},
        {"caseId": CASE_ID, "maxResults": 100, "nextToken": "n1"},
    )

    assert app.handler(sqs_event(message()), lambda_context) == {"batchItemFailures": []}

    annotation = resources.get_json(RAW, case_key(ACCOUNT, "17000000001", "annotation.json"))
    assert annotation["caseId"] == CASE_ID
    assert annotation["communicationCount"] == 3
    assert annotation["annotationText"].startswith("[2026-01-02T09:00:00Z] ops@example.com:\nOur ALB returns 504")
    assert annotation["annotationText"].endswith("That fixed it, thanks.")
    assert resources.messages("SUMMARY_QUEUE_URL") == [
        {
            "accountId": ACCOUNT,
            "caseId": CASE_ID,
            "displayId": "17000000001",
            "runId": "20260101T000000Z",
            "attempt": 1,
        }
    ]
    assert stub.assumed == [(ACCOUNT, "Support-Case-Analysis-Role", f"case-annotation-{ACCOUNT}")]
    assert emitted_metrics()["CasesAnnotated"] == 1
    stub.stubber.assert_no_pending_responses()


def test_duplicate_case_messages_fetch_once(resources, support, sqs_event, lambda_context):
    stub = support(app)
    stub.stubber.add_response("describe_communications", {"communications": []})
    assert app.handler(sqs_event(message(), message()), lambda_context) == {"batchItemFailures": []}
    assert len(resources.messages("SUMMARY_QUEUE_URL")) == 1
    stub.stubber.assert_no_pending_responses()


def test_failures_are_reported_per_record(resources, support, stub_client, sqs_event, lambda_context):
    stub = support(app)
    stub.stubber.add_response("describe_communications", {"communications": []})
    stub.stubber.add_client_error("describe_communications", service_error_code="CaseIdNotFound")

    event = sqs_event(message("1"), message("2", caseId="case-missing"), {"accountId": ACCOUNT})
    assert app.handler(event, lambda_context) == {
        "batchItemFailures": [{"itemIdentifier": "message-1"}, {"itemIdentifier": "message-2"}]
    }
    assert [item["displayId"] for item in resources.messages("SUMMARY_QUEUE_URL")] == ["1"]
    assert resources.keys(RAW) == [case_key(ACCOUNT, "1", "annotation.json")]


def test_role_denied_fails_the_record_for_redrive(resources, support, stub_client, sqs_event, lambda_context):
    support(app)
    stub_client("sts").add_client_error("assume_role", service_error_code="AccessDenied", http_status_code=403)
    with pytest.raises(BatchProcessingError):
        app.handler(sqs_event(message()), lambda_context)
    assert resources.messages("SUMMARY_QUEUE_URL") == []
