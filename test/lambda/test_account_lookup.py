from datetime import UTC, datetime

import boto3
import pytest
from account_lookup import app

BUCKET = "test-account-list"
MANAGEMENT = "123456789012"


def test_make_run_id():
    assert app.make_run_id(datetime(2026, 12, 9, 0, 0, 5, tzinfo=UTC)) == "20261209T000005Z"


def test_list_active_accounts_pages_and_filters(stub_client):
    stubber = stub_client("organizations")
    stubber.add_response(
        "list_accounts",
        {
            "Accounts": [
                {"Id": MANAGEMENT, "Name": "Management", "Status": "ACTIVE"},
                {"Id": "333333333333", "Name": "Workloads", "Status": "ACTIVE"},
                {"Id": "444444444444", "Name": "Closed", "Status": "SUSPENDED"},
            ],
            "NextToken": "page-2",
        },
        {},
    )
    stubber.add_response(
        "list_accounts",
        {
            "Accounts": [
                {"Id": "222222222222", "Name": "Sandbox", "State": "ACTIVE"},
                {"Id": "555555555555", "Name": "Closing", "State": "PENDING_CLOSURE", "Status": "ACTIVE"},
                {"Id": "666666666666"},
            ]
        },
        {"NextToken": "page-2"},
    )
    accounts, excluded = app.list_active_accounts(app.get_client("organizations"), MANAGEMENT)
    assert accounts == [
        {"accountId": "222222222222", "accountName": "Sandbox"},
        {"accountId": "333333333333", "accountName": "Workloads"},
    ]
    assert excluded == {"management": 1, "notActive": 3}
    stubber.assert_no_pending_responses()


def test_list_accounts_retries_throttling(stub_client, monkeypatch):
    stubber = stub_client("organizations")
    stubber.add_client_error("list_accounts", service_error_code="TooManyRequestsException")
    stubber.add_response("list_accounts", {"Accounts": [{"Id": "333333333333", "Name": "W", "Status": "ACTIVE"}]})
    monkeypatch.setattr("random.uniform", lambda low, high: 0.0)
    accounts, _ = app.list_active_accounts(app.get_client("organizations"), MANAGEMENT)
    assert [item["accountId"] for item in accounts] == ["333333333333"]


def test_handler_writes_account_list(resources, lambda_context, emitted_metrics):
    org = boto3.client("organizations", region_name="us-east-1")
    org.create_organization(FeatureSet="ALL")
    created = []
    for name in ("alpha", "beta", "gamma"):
        status = org.create_account(AccountName=name, Email=f"{name}@example.com")["CreateAccountStatus"]
        created.append(status["AccountId"])
    org.close_account(AccountId=created[2])

    result = app.handler({}, lambda_context)

    assert result["accountCount"] == 2
    assert result["excluded"] == {"management": 1, "notActive": 1}
    assert result["key"] == f"runs/{result['runId']}/accounts.json"
    document = resources.get_json(BUCKET, result["key"])
    assert document["runId"] == result["runId"]
    assert document["accountCount"] == 2
    ids = [account["accountId"] for account in document["accounts"]]
    assert ids == sorted(created[:2])
    assert MANAGEMENT not in ids
    assert {account["accountName"] for account in document["accounts"]} == {"alpha", "beta"}
    metrics = emitted_metrics()
    assert metrics["AccountsDiscovered"] == 2
    assert metrics["AccountsExcluded"] == 2


def test_handler_requires_configuration(resources, lambda_context, monkeypatch):
    monkeypatch.delenv("ACCOUNT_LIST_BUCKET")
    from common.errors import ConfigurationError

    with pytest.raises(ConfigurationError):
        app.handler({}, lambda_context)
