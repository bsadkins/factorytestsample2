import pytest
from botocore.exceptions import ClientError

from common import s3

RAW = "test-case-raw"
ACCOUNT = "222222222222"


def test_case_key_layout():
    assert s3.case_prefix(ACCOUNT, "17000000001") == f"account_number={ACCOUNT}/case_number=17000000001/"
    assert s3.case_key(ACCOUNT, "17000000001") == f"account_number={ACCOUNT}/case_number=17000000001/data.json"
    assert s3.case_key(ACCOUNT, "1", s3.ANNOTATION_FILE).endswith("/annotation.json")


def test_case_key_pattern():
    match = s3.CASE_KEY_PATTERN.match(f"account_number={ACCOUNT}/case_number=17000000001/failed.json")
    assert match is not None
    assert (match["account"], match["case"], match["file"]) == (ACCOUNT, "17000000001", "failed.json")
    assert s3.CASE_KEY_PATTERN.match("account_number=1234/case_number=1/data.json") is None
    assert s3.CASE_KEY_PATTERN.match(f"account_number={ACCOUNT}/case_number=1/nested/data.json") is None
    assert s3.CASE_KEY_PATTERN.match("runs/20260101T000000Z/accounts.json") is None


def test_write_and_read_json_round_trip(resources):
    key = s3.case_key(ACCOUNT, "1")
    s3.write_json(RAW, key, {"subject": "Résumé of the café outage", "count": 2})
    obj = resources.s3().get_object(Bucket=RAW, Key=key)
    body = obj["Body"].read().decode("utf-8")
    assert "\n" not in body
    assert "Résumé" in body
    assert obj["ContentType"] == "application/json"
    assert s3.read_json(RAW, key) == {"subject": "Résumé of the café outage", "count": 2}


def test_object_exists(resources):
    resources.put_json(RAW, "a/b.json", {})
    assert s3.object_exists(RAW, "a/b.json")
    assert not s3.object_exists(RAW, "a/missing.json")


def test_object_exists_propagates_other_errors(stub_client):
    stub_client("s3").add_client_error("head_object", service_error_code="403", http_status_code=403)
    with pytest.raises(ClientError):
        s3.object_exists(RAW, "a/b.json")


def test_delete_keys_batches_by_thousand(stub_client):
    stubber = stub_client("s3")
    keys = [f"k{index}" for index in range(1001)]
    stubber.add_response(
        "delete_objects",
        {"Errors": [{"Key": "k5", "Code": "AccessDenied", "Message": "denied"}]},
        {"Bucket": RAW, "Delete": {"Objects": [{"Key": key} for key in keys[:1000]], "Quiet": True}},
    )
    stubber.add_response(
        "delete_objects", {}, {"Bucket": RAW, "Delete": {"Objects": [{"Key": "k1000"}], "Quiet": True}}
    )
    assert s3.delete_keys(RAW, keys) == ["k5"]
    stubber.assert_no_pending_responses()


def test_delete_keys_with_moto(resources):
    for name in ("x/1.json", "x/2.json", "y/1.json"):
        resources.put_json(RAW, name, {})
    assert s3.delete_keys(RAW, ["x/1.json", "x/2.json"]) == []
    assert resources.keys(RAW) == ["y/1.json"]
    assert s3.delete_keys(RAW, []) == []


def test_iter_objects_follows_pagination(stub_client):
    stubber = stub_client("s3")
    stubber.add_response(
        "list_objects_v2",
        {"Contents": [{"Key": "a"}, {"Key": "b"}], "IsTruncated": True, "NextContinuationToken": "t1"},
        {"Bucket": RAW, "Prefix": "p/"},
    )
    stubber.add_response(
        "list_objects_v2",
        {"Contents": [{"Key": "c"}], "IsTruncated": False},
        {"Bucket": RAW, "Prefix": "p/", "ContinuationToken": "t1"},
    )
    stubber.add_response("list_objects_v2", {"IsTruncated": False}, {"Bucket": RAW, "Prefix": "empty/"})
    assert [item["Key"] for item in s3.iter_objects(RAW, "p/")] == ["a", "b", "c"]
    assert list(s3.iter_objects(RAW, "empty/")) == []


def test_list_case_numbers_follows_pagination(stub_client):
    stubber = stub_client("s3")
    prefix = f"account_number={ACCOUNT}/"
    stubber.add_response(
        "list_objects_v2",
        {
            "CommonPrefixes": [{"Prefix": f"{prefix}case_number=1/"}, {"Prefix": f"{prefix}other=2/"}],
            "IsTruncated": True,
            "NextContinuationToken": "t1",
        },
        {"Bucket": RAW, "Prefix": prefix, "Delimiter": "/"},
    )
    stubber.add_response(
        "list_objects_v2",
        {"CommonPrefixes": [{"Prefix": f"{prefix}case_number=3/"}], "IsTruncated": False},
        {"Bucket": RAW, "Prefix": prefix, "Delimiter": "/", "ContinuationToken": "t1"},
    )
    assert s3.list_case_numbers(RAW, ACCOUNT) == {"1", "3"}


def test_list_case_numbers_and_existing_cases_with_moto(resources):
    for display_id in ("100", "200", "300"):
        resources.put_json(RAW, s3.case_key(ACCOUNT, display_id), {})
    resources.put_json(RAW, s3.case_key("333333333333", "400"), {})
    assert s3.list_case_numbers(RAW, ACCOUNT) == {"100", "200", "300"}
    assert s3.get_existing_cases_batch(RAW, ACCOUNT, ["100", "300", "999"]) == {"100", "300"}
    assert s3.get_existing_cases_batch(RAW, ACCOUNT, []) == set()
    assert s3.list_case_numbers(RAW, "444444444444") == set()
