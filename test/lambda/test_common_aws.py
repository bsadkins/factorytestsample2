import pytest
from botocore.exceptions import ClientError

from common import aws as aws_utils
from common.errors import MemberRoleUnavailableError


def test_get_client_is_cached_until_reset():
    first = aws_utils.get_client("s3")
    assert aws_utils.get_client("s3") is first
    assert aws_utils.get_client("s3", "eu-west-1") is not first
    aws_utils.reset_clients()
    assert aws_utils.get_client("s3") is not first


def test_error_code(make_client_error):
    assert aws_utils.error_code(make_client_error("ThrottlingException")) == "ThrottlingException"
    assert aws_utils.error_code(ValueError("boom")) == ""


def test_retry_with_backoff_retries_throttling_then_succeeds(make_client_error):
    delays: list[float] = []
    calls = {"count": 0}

    @aws_utils.retry_with_backoff(max_attempts=4, base_delay=1.0, max_delay=3.0, sleep=delays.append)
    def flaky() -> str:
        calls["count"] += 1
        if calls["count"] < 3:
            raise make_client_error("Throttling")
        return "ok"

    assert flaky() == "ok"
    assert calls["count"] == 3
    assert len(delays) == 2
    assert 0 <= delays[0] <= 1.0
    assert 0 <= delays[1] <= 2.0


def test_retry_with_backoff_caps_delay(make_client_error):
    delays: list[float] = []

    @aws_utils.retry_with_backoff(max_attempts=6, base_delay=10.0, max_delay=0.25, sleep=delays.append)
    def always_throttled() -> None:
        raise make_client_error("SlowDown")

    with pytest.raises(ClientError):
        always_throttled()
    assert len(delays) == 5
    assert all(0 <= delay <= 0.25 for delay in delays)


def test_retry_with_backoff_gives_up_after_max_attempts(make_client_error):
    delays: list[float] = []

    @aws_utils.retry_with_backoff(max_attempts=3, sleep=delays.append)
    def always_unavailable() -> None:
        raise make_client_error("ServiceUnavailable")

    with pytest.raises(ClientError):
        always_unavailable()
    assert len(delays) == 2


def test_retry_with_backoff_does_not_retry_other_errors(make_client_error):
    delays: list[float] = []

    @aws_utils.retry_with_backoff(sleep=delays.append)
    def denied() -> None:
        raise make_client_error("AccessDeniedException")

    with pytest.raises(ClientError):
        denied()
    assert delays == []


def test_retry_with_backoff_retries_extra_exception_types():
    delays: list[float] = []
    calls = {"count": 0}

    @aws_utils.retry_with_backoff(retry_exceptions=(ConnectionError,), sleep=delays.append)
    def flaky() -> int:
        calls["count"] += 1
        if calls["count"] == 1:
            raise ConnectionError("reset")
        return calls["count"]

    assert flaky() == 2
    assert len(delays) == 1


def test_partition_for_region():
    assert aws_utils.partition_for_region("us-east-1") == "aws"
    assert aws_utils.partition_for_region("cn-north-1") == "aws-cn"
    assert aws_utils.partition_for_region("us-gov-west-1") == "aws-us-gov"


def test_assume_role_returns_session_with_role_credentials(resources):
    session = aws_utils.assume_role("333333333333", "Support-Case-Analysis-Role", "case-retrieval")
    credentials = session.get_credentials()
    assert credentials.access_key != "testing"
    assert credentials.token
    assert session.region_name == "us-east-1"


def test_assume_role_sanitises_session_name_and_builds_arn(stub_client):
    stubber = stub_client("sts")
    stubber.add_response(
        "assume_role",
        {
            "Credentials": {
                "AccessKeyId": "AKIAEXAMPLEEXAMPLE12",
                "SecretAccessKey": "secret",
                "SessionToken": "token",
                "Expiration": "2030-01-01T00:00:00Z",
            }
        },
        {
            "RoleArn": "arn:aws:iam::333333333333:role/Support-Case-Analysis-Role",
            "RoleSessionName": ("bad-name-with-spaces-" + "x" * 60)[:64],
            "DurationSeconds": 900,
        },
    )
    session = aws_utils.assume_role("333333333333", "Support-Case-Analysis-Role", "bad name/with spaces " + "x" * 60)
    assert session.get_credentials().access_key == "AKIAEXAMPLEEXAMPLE12"
    stubber.assert_no_pending_responses()


@pytest.mark.parametrize("code", ["AccessDenied", "AccessDeniedException", "InvalidClientTokenId"])
def test_assume_role_access_denied_raises_member_role_unavailable(stub_client, code):
    stub_client("sts").add_client_error("assume_role", service_error_code=code, http_status_code=403)
    with pytest.raises(MemberRoleUnavailableError):
        aws_utils.assume_role("333333333333", "Support-Case-Analysis-Role", "session")


def test_assume_role_other_errors_propagate(stub_client):
    stub_client("sts").add_client_error("assume_role", service_error_code="RegionDisabledException")
    with pytest.raises(ClientError) as raised:
        aws_utils.assume_role("333333333333", "Support-Case-Analysis-Role", "session")
    assert not isinstance(raised.value, MemberRoleUnavailableError)
