"""MCP server: JSON-RPC 2.0 over HTTPS (MCP Streamable HTTP, JSON responses) behind API Gateway.

API Gateway authenticates every request with IAM (SigV4) and the resource policy limits callers to
the Organization. This function enforces the 32 KB body cap, validates the JSON-RPC envelope and
each tool's arguments, and allowlists read-only SQL.
"""

import base64
import json
import time
from typing import Any

from aws_lambda_powertools import Logger, Metrics, Tracer
from aws_lambda_powertools.metrics import MetricUnit
from aws_lambda_powertools.utilities.typing import LambdaContext

from mcp_server.athena_runner import QueryFailedError
from mcp_server.sql_guard import SqlRejectedError
from mcp_server.tools import ToolContext, ToolError, call_tool, list_tools
from mcp_server.validation import InvalidArgumentsError

logger = Logger()
tracer = Tracer()
metrics = Metrics()

MAX_BODY_BYTES = 32 * 1024
LATEST_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2025-06-18", "2025-03-26", "2024-11-05"})
SERVER_INFO = {"name": "case-insights", "title": "AWS Support Case Insights", "version": "1.0.0"}
INSTRUCTIONS = (
    "Tools for analysing resolved AWS Support cases across the Organization: RCA and resilience "
    "lifecycle distributions, service trends, temporal patterns, read-only Athena SQL and Bedrock analysis."
)

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
INTEGRATION_TIMEOUT_SECONDS = 29.0


class JsonRpcError(Exception):
    """An error returned as a JSON-RPC error object."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _http(status: int, payload: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
        "body": json.dumps(payload) if payload is not None else "",
    }


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _tool_result(payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, default=str)}],
        "structuredContent": payload,
        "isError": is_error,
    }


def _call_tool(params: dict[str, Any], deadline: float) -> dict[str, Any]:
    name = params.get("name")
    if not isinstance(name, str):
        raise JsonRpcError(INVALID_PARAMS, "params.name must be a string")
    metrics.add_metric(name="McpToolCalls", unit=MetricUnit.Count, value=1)
    started = time.perf_counter()
    try:
        result = call_tool(name, params.get("arguments"), ToolContext(deadline=deadline, metrics=metrics))
    except KeyError as exc:
        raise JsonRpcError(INVALID_PARAMS, f"Unknown tool: {name}") from exc
    except InvalidArgumentsError as exc:
        raise JsonRpcError(INVALID_PARAMS, f"Invalid arguments for {name}: {exc}") from exc
    except SqlRejectedError as exc:
        metrics.add_metric(name="McpSqlRejected", unit=MetricUnit.Count, value=1)
        logger.warning("SQL rejected", extra={"tool": name, "reason": str(exc)})
        return _tool_result({"error": f"SQL rejected: {exc}"}, is_error=True)
    except (QueryFailedError, ToolError) as exc:
        metrics.add_metric(name="McpToolErrors", unit=MetricUnit.Count, value=1)
        logger.warning("Tool failed", extra={"tool": name, "reason": str(exc)})
        return _tool_result({"error": str(exc)}, is_error=True)
    except Exception:
        metrics.add_metric(name="McpToolErrors", unit=MetricUnit.Count, value=1)
        logger.exception("Tool raised an unexpected error", extra={"tool": name})
        return _tool_result({"error": "Internal error; see the MCP server logs for this request ID."}, is_error=True)
    logger.info("Tool call", extra={"tool": name, "durationMs": round((time.perf_counter() - started) * 1000)})
    return _tool_result(result)


def dispatch(method: str, params: dict[str, Any], deadline: float) -> dict[str, Any]:
    """Route one JSON-RPC request to its handler."""
    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
            "instructions": INSTRUCTIONS,
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": list_tools()}
    if method == "tools/call":
        return _call_tool(params, deadline)
    raise JsonRpcError(METHOD_NOT_FOUND, f"Method not found: {method}")


def _remaining_seconds(context: LambdaContext) -> float:
    try:
        return float(context.get_remaining_time_in_millis()) / 1000.0
    except AttributeError:
        return INTEGRATION_TIMEOUT_SECONDS


@logger.inject_lambda_context(log_event=False, correlation_id_path="requestContext.requestId")
@tracer.capture_lambda_handler
@metrics.log_metrics(raise_on_empty_metrics=False)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    """API Gateway proxy entry point."""
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode("utf-8", errors="replace")
    if len(body.encode("utf-8")) > MAX_BODY_BYTES:
        return _http(413, _error(None, INVALID_REQUEST, "Request body exceeds 32 KB"))
    try:
        message = json.loads(body)
    except json.JSONDecodeError:
        return _http(400, _error(None, PARSE_ERROR, "Parse error"))
    if not isinstance(message, dict):
        return _http(400, _error(None, INVALID_REQUEST, "Batch requests are not supported"))
    request_id = message.get("id")
    method = message.get("method")
    if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
        return _http(400, _error(request_id, INVALID_REQUEST, "Invalid Request"))
    if "id" not in message:
        return _http(202, None)
    params = message.get("params") or {}
    if not isinstance(params, dict):
        return _http(200, _error(request_id, INVALID_PARAMS, "params must be an object"))

    deadline = time.monotonic() + min(INTEGRATION_TIMEOUT_SECONDS, _remaining_seconds(context)) - 2.0
    try:
        result = dispatch(method, params, deadline)
    except JsonRpcError as exc:
        return _http(200, _error(request_id, exc.code, exc.message))
    return _http(200, {"jsonrpc": "2.0", "id": request_id, "result": result})
