from datetime import UTC, datetime

import pytest
from aws_lambda_powertools.utilities.batch.exceptions import BatchProcessingError
from botocore.stub import ANY
from case_retrieval import app

from common.errors import MemberRoleUnavailableError, SupportPlanRequiredError, ValidationError
from common.s3 import case_key

ACCOUNT = "222222222222"
OTHER_ACCOUNT = "333333333333"
RAW = "test-case-raw"
PROCESSED = "test-case-processed"


def case(display_id: str, status: str = "resolved") -> dict:
    return {
        "caseId": f"case-{ACCOUNT}-muen-2026-{display_id}",
        "displayId": display_id,
        "subject": f"Subject {display_id}",
        "status": status,
        "serviceCode": "amazon-elastic-compute-cloud-linux",
        "categoryCode": "instance-issue",
        "severityCode": "normal",
        "submittedBy": "ops@example.com",
        "timeCreated": "2026-01-02T03:04:05.000Z",
    }


def describe_params(next_token: str | None = None) -> dict:
    params = {
        "afterTime": ANY,
        "includeResolvedCases": True,
        "includeCommunications": False,
        "language": "en",
        "maxResults": 100,
    }
    if next_token:
        params["nextToken"] = next_token
    return params


def message(account_id: str = ACCOUNT, **extra) -> dict:
    return {"accountId": account_id, "accountName": "Workloads", "runId": "20260101T000000Z", **extra}


@pytest.mark.parametrize(
    ("moment", "months", "expected"),
    [
        (datetime(2026, 12, 9, tzinfo=UTC), 12, datetime(2025, 12, 9, tzinfo=UTC)),
        (datetime(2026, 3, 31, tzinfo=UTC), 1, datetime(2026, 2, 28, tzinfo=UTC)),
        (datetime(2024, 3, 31, tzinfo=UTC), 1, datetime(2024, 2, 29, tzinfo=UTC)),
        (datetime(2026, 1, 15, tzinfo=UTC), 1, datetime(2025, 12, 15, tzinfo=UTC)),
        (datetime(2026, 5, 31, tzinfo=UTC), 3, datetime(2026, 2, 28, tzinfo=UTC)),
    ],
)
def test_subtract_months(moment, months, expected):
    assert app.subtract_months(moment, months) == expected


def test_parse_account_message():
    assert app.parse_account_message({"accountId": ACCOUNT}) == {
        "accountId": ACCOUNT,
        "accountName": "",
        "runId": "manual",
    }
    for body in (None, "x", {"accountId": "123"}, {}):
        with pytest.raises(ValidationError):
            app.parse_account_message(body)


def test_fetch_resolved_cases_pages_and_keeps_resolved_only(support):
    stub = support(app)
    stub.stubber.add_response(
        "describe_cases", {"cases": [case("1"), case("2", "opened")], "nextToken": "n1"}, describe_params()
    )
    stub.stubber.add_response(
        "describe_cases", {"cases": [case("3"), case("4", "pending-customer-action")]}, describe_params("n1")
    )
    cases = app.fetch_resolved_cases(stub.session.client("support"), datetime(2025, 1, 1, tzinfo=UTC))
    assert [item["displayId"] for item in cases] == ["1", "3"]
    stub.stubber.assert_no_pending_responses()


@pytest.mark.parametrize(
    ("code", "exception"),
    [
        ("SubscriptionRequiredException", SupportPlanRequiredError),
        ("AccessDeniedException", MemberRoleUnavailableError),
        ("AccessDenied", MemberRoleUnavailableError),
    ],
)
def test_fetch_resolved_cases_maps_account_errors(support, code, exception):
    stub = support(app)
    stub.stubber.add_client_error("describe_cases", service_error_code=code)
    with pytest.raises(exception):
        app.fetch_resolved_cases(stub.session.client("support"), datetime(2025, 1, 1, tzinfo=UTC))


def test_handler_stores_and_queues_only_new_resolved_cases(
    resources, support, sqs_event, lambda_context, emitted_metrics
):
    stub = support(app)
    resources.put_json(PROCESSED, case_key(ACCOUNT, "100"), {"displayId": "100"})
    resources.put_json(RAW, case_key(ACCOUNT, "100"), {"displayId": "100"})
    resources.put_json(RAW, case_key(ACCOUNT, "200"), {"displayId": "200"})
    stub.stubber.add_response(
        "describe_cases", {"cases": [case("100"), case("200")], "nextToken": "n1"}, describe_params()
    )
    stub.stubber.add_response("describe_cases", {"cases": [case("300"), case("400", "opened")]}, describe_params("n1"))

    result = app.handler(sqs_event(message()), lambda_context)

    assert result == {"batchItemFailures": []}
    assert stub.assumed == [(ACCOUNT, "Support-Case-Analysis-Role", f"case-retrieval-{ACCOUNT}")]
    assert stub.session.regions == ["us-east-1"]
    raw = resources.get_json(RAW, case_key(ACCOUNT, "300"))
    assert raw["caseId"] == case("300")["caseId"]
    assert raw["accountId"] == ACCOUNT
    assert raw["accountName"] == "Workloads"
    assert raw["runId"] == "20260101T000000Z"
    assert raw["status"] == "resolved"
    assert resources.keys(RAW, f"account_number={ACCOUNT}/case_number=400/") == []
    assert resources.messages("ANNOTATION_QUEUE_URL") == [
        {
            "accountId": ACCOUNT,
            "accountName": "Workloads",
            "caseId": case("300")["caseId"],
            "displayId": "300",
            "runId": "20260101T000000Z",
        }
    ]
    metrics = emitted_metrics()
    assert metrics["CasesRetrieved"] == 1
    assert metrics["CasesAlreadyProcessed"] == 1
    stub.stubber.assert_no_pending_responses()


def test_handler_skips_account_when_member_role_cannot_be_assumed(
    resources, support, stub_client, sqs_event, lambda_context, emitted_metrics
):
    stub = support(app)
    stub_client("sts").add_client_error("assume_role", service_error_code="AccessDenied", http_status_code=403)

    assert app.handler(sqs_event(message()), lambda_context) == {"batchItemFailures": []}

    assert stub.assumed == []
    assert resources.messages("ANNOTATION_QUEUE_URL") == []
    metrics = emitted_metrics()
    assert metrics["AccountsSkipped"] == 1
    assert metrics["AccountsSkippedNoRole"] == 1
    assert "AccountsSkippedNoSupportPlan" not in metrics


def test_handler_skips_account_without_support_plan(resources, support, sqs_event, lambda_context, emitted_metrics):
    stub = support(app)
    stub.stubber.add_client_error(
        "describe_cases",
        service_error_code="SubscriptionRequiredException",
        service_message="AWS Premium Support Subscription is required to use this service.",
    )

    assert app.handler(sqs_event(message()), lambda_context) == {"batchItemFailures": []}

    assert resources.keys(RAW) == []
    metrics = emitted_metrics()
    assert metrics["AccountsSkipped"] == 1
    assert metrics["AccountsSkippedNoSupportPlan"] == 1


def test_handler_skips_account_when_support_api_denied(resources, support, sqs_event, lambda_context, emitted_metrics):
    stub = support(app)
    stub.stubber.add_client_error("describe_cases", service_error_code="AccessDeniedException")
    assert app.handler(sqs_event(message()), lambda_context) == {"batchItemFailures": []}
    assert emitted_metrics()["AccountsSkippedNoRole"] == 1


def test_handler_reports_batch_item_failures(resources, support, sqs_event, lambda_context):
    stub = support(app)
    stub.stubber.add_response("describe_cases", {"cases": [case("500")]}, describe_params())
    stub.stubber.add_client_error("describe_cases", service_error_code="CaseCreationLimitExceeded")

    event = sqs_event(message(), message(OTHER_ACCOUNT), {"accountId": "not-an-account"})
    result = app.handler(event, lambda_context)

    assert result == {"batchItemFailures": [{"itemIdentifier": "message-1"}, {"itemIdentifier": "message-2"}]}
    assert [item["displayId"] for item in resources.messages("ANNOTATION_QUEUE_URL")] == ["500"]


def test_handler_removes_raw_marker_when_queueing_fails(resources, support, sqs_event, lambda_context, monkeypatch):
    stub = support(app)
    stub.stubber.add_response("describe_cases", {"cases": [case("600")]}, describe_params())

    def fail(queue_url, body):
        raise RuntimeError("SQS unavailable")

    monkeypatch.setattr(app, "send_message", fail)
    with pytest.raises(BatchProcessingError):
        app.handler(sqs_event(message()), lambda_context)
    assert resources.keys(RAW) == []


def test_duplicate_account_messages_are_processed_once(resources, support, sqs_event, lambda_context):
    stub = support(app)
    stub.stubber.add_response("describe_cases", {"cases": [case("700")]}, describe_params())

    assert app.handler(sqs_event(message(), message()), lambda_context) == {"batchItemFailures": []}
    assert app.handler(sqs_event(message()), lambda_context) == {"batchItemFailures": []}

    assert len(stub.assumed) == 1
    assert [item["displayId"] for item in resources.messages("ANNOTATION_QUEUE_URL")] == ["700"]
    stub.stubber.assert_no_pending_responses()


def test_lookback_months_is_validated(resources, support, sqs_event, lambda_context, monkeypatch):
    support(app)
    monkeypatch.setenv("LOOKBACK_MONTHS", "13")
    with pytest.raises(BatchProcessingError):
        app.handler(sqs_event(message()), lambda_context)
