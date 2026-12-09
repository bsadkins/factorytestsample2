"""Tests for scripts/mcp_aws_client.py. HTTP is faked; nothing leaves the process."""

import io
import json
import urllib.error
from email.message import Message
from typing import Any

import mcp_aws_client as client
import pytest
from botocore.credentials import Credentials
from botocore.exceptions import NoCredentialsError

URL = "https://abc123.execute-api.eu-west-2.amazonaws.com/v1/mcp"


class FakeResponse:
    def __init__(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        self.status = status
        self._body = body
        self.headers = Message()
        for name, value in (headers or {}).items():
            self.headers[name] = value

    def read(self, amt: int | None = None) -> bytes:
        return self._body

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None


class FakeOpener:
    """Records each request and replays queued responses or exceptions."""

    def __init__(self, *results: Any) -> None:
        self.results = list(results)
        self.requests: list[Any] = []
        self.timeouts: list[float] = []

    def __call__(self, request: Any, timeout: float) -> FakeResponse:
        self.requests.append(request)
        self.timeouts.append(timeout)
        result = self.results.pop(0) if self.results else ok({})
        if isinstance(result, BaseException):
            raise result
        return result


def ok(result: Any, request_id: Any = 1, headers: dict[str, str] | None = None) -> FakeResponse:
    return FakeResponse(200, json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}).encode(), headers)


def http_error(status: int, body: bytes = b"") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(URL, status, "error", Message(), io.BytesIO(body))


def make_bridge(opener: FakeOpener, provider: Any = None) -> client.McpBridge:
    credentials = Credentials("AKIDEXAMPLE", "secret", "session-token")
    return client.McpBridge(URL, "eu-west-2", provider or (lambda: credentials), timeout=12.5, opener=opener)


def headers_of(request: Any) -> dict[str, str]:
    return {name.lower(): value for name, value in request.header_items()}


def request_line(request_id: Any = 1, method: str = "tools/list", **params: Any) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})


def test_requests_are_sigv4_signed_for_execute_api() -> None:
    opener = FakeOpener(ok({"tools": []}))
    output = make_bridge(opener).handle_line(request_line())

    assert json.loads(output or "") == {"jsonrpc": "2.0", "id": 1, "result": {"tools": []}}
    (request,) = opener.requests
    headers = headers_of(request)
    assert request.get_method() == "POST"
    assert request.full_url == URL
    assert headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
    assert "/eu-west-2/execute-api/aws4_request" in headers["authorization"]
    assert "SignedHeaders=" in headers["authorization"] and "x-amz-date" in headers["authorization"]
    assert headers["x-amz-date"]
    assert headers["x-amz-security-token"] == "session-token"
    assert headers["content-type"] == "application/json"
    assert json.loads(request.data) == json.loads(request_line())
    assert opener.timeouts == [12.5]


def test_notifications_produce_no_output_even_on_error() -> None:
    notification = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
    opener = FakeOpener(FakeResponse(202, b""), http_error(500))
    bridge = make_bridge(opener)

    assert bridge.handle_line(notification) is None
    assert bridge.handle_line(notification) is None
    assert len(opener.requests) == 2


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, client.AUTH_ERROR),
        (403, client.AUTH_ERROR),
        (429, client.THROTTLED_ERROR),
        (500, client.SERVER_ERROR),
        (502, client.SERVER_ERROR),
        (404, client.HTTP_ERROR),
        (413, client.INVALID_REQUEST),
    ],
)
def test_http_errors_become_json_rpc_errors_with_the_request_id(status: int, code: int) -> None:
    opener = FakeOpener(http_error(status, b'{"message":"Forbidden"}'))
    response = json.loads(make_bridge(opener).handle_line(request_line(request_id="abc")) or "")

    assert response["id"] == "abc"
    assert response["error"]["code"] == code
    assert response["error"]["data"]["httpStatus"] == status
    assert response["error"]["data"]["detail"] == "Forbidden"


def test_json_rpc_error_bodies_are_passed_through_with_the_id_filled_in() -> None:
    body = json.dumps(
        {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Request body exceeds 32 KB"}}
    )
    opener = FakeOpener(http_error(413, body.encode()))
    response = json.loads(make_bridge(opener).handle_line(request_line(request_id=7)) or "")

    assert response == {"jsonrpc": "2.0", "id": 7, "error": {"code": -32600, "message": "Request body exceeds 32 KB"}}


@pytest.mark.parametrize(
    ("exception", "text"),
    [
        (urllib.error.URLError("Name or service not known"), "Could not reach"),
        (TimeoutError("timed out"), "Timed out after 12.5s"),
        (ConnectionResetError("reset"), "Network error"),
    ],
)
def test_network_failures_become_json_rpc_errors(exception: BaseException, text: str) -> None:
    response = json.loads(make_bridge(FakeOpener(exception)).handle_line(request_line(request_id=3)) or "")

    assert response["id"] == 3
    assert response["error"]["code"] == client.NETWORK_ERROR
    assert text in response["error"]["message"]


def test_requests_over_32_kb_are_rejected_without_calling_the_api() -> None:
    opener = FakeOpener()
    line = request_line(request_id=9, method="tools/call", name="query_athena", arguments={"sql": "x" * 33_000})
    response = json.loads(make_bridge(opener).handle_line(line) or "")

    assert response["id"] == 9
    assert response["error"]["code"] == client.INVALID_REQUEST
    assert "32 KB" in response["error"]["message"]
    assert opener.requests == []


def test_a_request_just_under_the_cap_is_sent() -> None:
    opener = FakeOpener(ok({}))
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"arguments": {"sql": ""}}}
    overhead = len(json.dumps(message, separators=(",", ":")).encode())
    message["params"]["arguments"]["sql"] = "x" * (client.MAX_BODY_BYTES - overhead)

    make_bridge(opener).handle_line(json.dumps(message))
    assert len(opener.requests[0].data) == client.MAX_BODY_BYTES


def test_invalid_input_lines() -> None:
    bridge = make_bridge(FakeOpener())

    assert bridge.handle_line("   \n") is None
    assert json.loads(bridge.handle_line("{not json") or "")["error"]["code"] == client.PARSE_ERROR
    assert json.loads(bridge.handle_line("42") or "")["error"]["code"] == client.INVALID_REQUEST
    assert json.loads(bridge.handle_line("[]") or "")["error"]["code"] == client.INVALID_REQUEST


def test_batches_are_split_and_notifications_dropped() -> None:
    opener = FakeOpener(ok({"tools": []}, request_id=1), FakeResponse(202, b""))
    line = json.dumps(
        [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 0}},
        ]
    )
    responses = json.loads(make_bridge(opener).handle_line(line) or "")

    assert [item["id"] for item in responses] == [1]
    assert len(opener.requests) == 2


def test_missing_credentials_become_an_error() -> None:
    def no_credentials() -> Credentials:
        raise NoCredentialsError()

    opener = FakeOpener()
    response = json.loads(make_bridge(opener, no_credentials).handle_line(request_line()) or "")

    assert response["error"]["code"] == client.CREDENTIALS_ERROR
    assert opener.requests == []


def test_non_json_success_response_is_an_internal_error() -> None:
    response = json.loads(make_bridge(FakeOpener(FakeResponse(200, b"<html>"))).handle_line(request_line()) or "")
    assert response["error"]["code"] == client.INTERNAL_ERROR


def test_session_id_and_protocol_version_are_sent_after_initialize() -> None:
    initialize = ok({"protocolVersion": "2025-06-18", "capabilities": {}}, headers={"Mcp-Session-Id": "session-1"})
    opener = FakeOpener(initialize, ok({}, request_id=2))
    bridge = make_bridge(opener)

    bridge.handle_line(request_line(request_id=1, method="initialize", protocolVersion="2025-06-18"))
    bridge.handle_line(request_line(request_id=2, method="ping"))

    assert "mcp-session-id" not in headers_of(opener.requests[0])
    second = headers_of(opener.requests[1])
    assert second["mcp-session-id"] == "session-1"
    assert second["mcp-protocol-version"] == "2025-06-18"


def test_run_writes_one_line_per_response() -> None:
    opener = FakeOpener(ok({}, request_id=1), FakeResponse(202, b""), ok({}, request_id=2))
    stdin = io.StringIO(
        request_line(request_id=1, method="ping")
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
        + "\n"
        + request_line(request_id=2, method="ping")
        + "\n"
    )
    stdout = io.StringIO()

    client.run(make_bridge(opener), stdin, stdout, workers=1)

    lines = stdout.getvalue().splitlines()
    assert sorted(json.loads(line)["id"] for line in lines) == [1, 2]


def test_url_and_region_helpers() -> None:
    assert client.region_from_url(URL) == "eu-west-2"
    assert client.region_from_url("https://example.com/mcp") is None
    with pytest.raises(ValueError, match="https"):
        client.validate_url("http://abc.execute-api.us-east-1.amazonaws.com/v1/mcp")
    with pytest.raises(ValueError):
        client.McpBridge("file:///etc/passwd", "us-east-1", lambda: Credentials("a", "b"))


def test_main_requires_a_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MCP_SERVER_URL", raising=False)
    assert client.main([]) == 2
    assert client.main(["--url", "http://insecure.example.com"]) == 2


def test_main_derives_the_region_from_the_url(monkeypatch: pytest.MonkeyPatch, fake_aws: None) -> None:
    captured: dict[str, Any] = {}

    def fake_run(bridge: client.McpBridge, stdin: Any, stdout: Any, *, workers: int) -> None:
        captured.update(region=bridge.region, url=bridge.url, workers=workers)

    monkeypatch.delenv("AWS_REGION")
    monkeypatch.delenv("AWS_DEFAULT_REGION")
    monkeypatch.setattr(client, "run", fake_run)

    assert client.main(["--url", URL, "--workers", "2"]) == 0
    assert captured == {"region": "eu-west-2", "url": URL, "workers": 2}


def test_boto3_credentials_provider_freezes_credentials(fake_aws: None) -> None:
    credentials = client.boto3_credentials_provider(None)()
    assert credentials.access_key == "testing"
    assert credentials.token == "testing"
