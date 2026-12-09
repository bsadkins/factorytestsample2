import base64
import json
from dataclasses import dataclass

import pytest
from mcp_server import app, tools
from mcp_server.athena_runner import QueryFailedError, QueryResult


def request(payload, *, raw: str | None = None, base64_encoded: bool = False) -> dict:
    body = raw if raw is not None else json.dumps(payload)
    if base64_encoded:
        body = base64.b64encode(body.encode("utf-8")).decode("ascii")
    return {"body": body, "isBase64Encoded": base64_encoded, "requestContext": {"requestId": "req-1"}}


def rpc(method: str, params=None, request_id=1) -> dict:
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def call(event, context) -> tuple[int, dict | None]:
    response = app.handler(event, context)
    assert response["headers"]["Content-Type"] == "application/json"
    assert response["headers"]["Cache-Control"] == "no-store"
    return response["statusCode"], json.loads(response["body"]) if response["body"] else None


@pytest.fixture
def fake_query(monkeypatch):
    calls: list[str] = []

    def run(sql, *, max_rows=1000, timeout_seconds=25.0):
        calls.append(sql)
        return QueryResult(["n"], [{"n": "1"}], 10, False, "qid")

    monkeypatch.setattr(tools, "run_query", run)
    return calls


@pytest.mark.parametrize(
    ("requested", "expected"), [("2025-03-26", "2025-03-26"), ("1999-01-01", "2025-06-18"), (None, "2025-06-18")]
)
def test_initialize(lambda_context, requested, expected):
    status, body = call(request(rpc("initialize", {"protocolVersion": requested})), lambda_context)
    assert status == 200
    assert body["id"] == 1
    result = body["result"]
    assert result["protocolVersion"] == expected
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    assert result["serverInfo"]["name"] == "case-insights"
    assert result["instructions"]


def test_ping_and_tools_list(lambda_context):
    assert call(request(rpc("ping")), lambda_context) == (200, {"jsonrpc": "2.0", "id": 1, "result": {}})
    status, body = call(request(rpc("tools/list", request_id="abc")), lambda_context)
    assert status == 200
    assert body["id"] == "abc"
    assert len(body["result"]["tools"]) == 8
    assert {tool["name"] for tool in body["result"]["tools"]} == set(tools.TOOLS)


def test_tools_call_success(lambda_context, fake_query, emitted_metrics):
    status, body = call(
        request(rpc("tools/call", {"name": "query_athena", "arguments": {"sql": "SELECT 1 AS n"}})), lambda_context
    )
    assert status == 200
    result = body["result"]
    assert result["isError"] is False
    assert result["structuredContent"]["rows"] == [{"n": "1"}]
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    assert fake_query == ["SELECT 1 AS n"]
    assert emitted_metrics()["McpToolCalls"] == 1


def test_tools_call_rejects_non_select_sql(lambda_context, fake_query, emitted_metrics):
    status, body = call(
        request(rpc("tools/call", {"name": "query_athena", "arguments": {"sql": "DROP TABLE case_summary"}})),
        lambda_context,
    )
    assert status == 200
    assert body["result"]["isError"] is True
    assert body["result"]["structuredContent"]["error"].startswith("SQL rejected: Only SELECT")
    assert fake_query == []
    assert emitted_metrics()["McpSqlRejected"] == 1


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"name": "nope"}, "Unknown tool: nope"),
        ({"name": "query_athena", "arguments": {}}, "Invalid arguments for query_athena: Missing required"),
        ({"name": "get_case_summary", "arguments": {"severity": "meh"}}, "severity must be one of"),
        ({"name": "query_athena", "arguments": "SELECT 1"}, "arguments must be an object"),
        ({"arguments": {}}, "params.name must be a string"),
    ],
)
def test_tools_call_invalid_params(lambda_context, params, message):
    status, body = call(request(rpc("tools/call", params)), lambda_context)
    assert status == 200
    assert body["error"]["code"] == app.INVALID_PARAMS
    assert message in body["error"]["message"]


@pytest.mark.parametrize(
    ("exception", "message"),
    [
        (QueryFailedError("Query failed: bytes scanned limit"), "Query failed: bytes scanned limit"),
        (tools.ToolError("tool broke"), "tool broke"),
        (RuntimeError("secret internals"), "Internal error; see the MCP server logs for this request ID."),
    ],
)
def test_tools_call_errors_become_tool_errors(lambda_context, monkeypatch, emitted_metrics, exception, message):
    def explode(sql, **kwargs):
        raise exception

    monkeypatch.setattr(tools, "run_query", explode)
    status, body = call(request(rpc("tools/call", {"name": "get_case_summary"})), lambda_context)
    assert status == 200
    assert body["result"]["isError"] is True
    assert body["result"]["structuredContent"] == {"error": message}
    assert "secret internals" not in json.dumps(body)
    assert emitted_metrics()["McpToolErrors"] == 1


def test_unknown_method(lambda_context):
    status, body = call(request(rpc("resources/list")), lambda_context)
    assert status == 200
    assert body["error"] == {"code": app.METHOD_NOT_FOUND, "message": "Method not found: resources/list"}


@pytest.mark.parametrize(
    ("event", "status", "code"),
    [
        (request(None, raw="{not json"), 400, app.PARSE_ERROR),
        (request(None, raw=""), 400, app.PARSE_ERROR),
        (request([rpc("ping")]), 400, app.INVALID_REQUEST),
        (request({"jsonrpc": "1.0", "id": 1, "method": "ping"}), 400, app.INVALID_REQUEST),
        (request({"jsonrpc": "2.0", "id": 1, "method": 5}), 400, app.INVALID_REQUEST),
        (request(rpc("ping", params=[1])), 200, app.INVALID_PARAMS),
        (request(None, raw=json.dumps(rpc("ping")) + " " * (32 * 1024)), 413, app.INVALID_REQUEST),
    ],
)
def test_envelope_errors(lambda_context, event, status, code):
    actual_status, body = call(event, lambda_context)
    assert actual_status == status
    assert body["error"]["code"] == code


def test_notifications_get_202_without_body(lambda_context):
    response = app.handler(request({"jsonrpc": "2.0", "method": "notifications/initialized"}), lambda_context)
    assert response["statusCode"] == 202
    assert response["body"] == ""


def test_base64_body_and_missing_body(lambda_context):
    assert call(request(rpc("ping"), base64_encoded=True), lambda_context)[0] == 200
    status, body = call({"requestContext": {"requestId": "r"}}, lambda_context)
    assert status == 400
    assert body["error"]["code"] == app.PARSE_ERROR


@dataclass
class ContextWithoutDeadline:
    function_name: str = "mcp"
    function_version: str = "$LATEST"
    memory_limit_in_mb: int = 256
    invoked_function_arn: str = "arn:aws:lambda:us-east-1:123456789012:function:mcp"
    aws_request_id: str = "id"


def test_remaining_time_falls_back_to_integration_timeout(lambda_context):
    assert app._remaining_seconds(ContextWithoutDeadline()) == app.INTEGRATION_TIMEOUT_SECONDS
    lambda_context.remaining_ms = 5000
    assert app._remaining_seconds(lambda_context) == 5.0


def test_deadline_respects_lambda_remaining_time(lambda_context, monkeypatch):
    seen: list[float] = []

    def run(sql, *, max_rows=1000, timeout_seconds=25.0):
        seen.append(timeout_seconds)
        return QueryResult([], [], 0, False, "qid")

    monkeypatch.setattr(tools, "run_query", run)
    lambda_context.remaining_ms = 10_000
    call(request(rpc("tools/call", {"name": "get_case_summary"})), lambda_context)
    assert 1.0 <= seen[0] <= 8.0
