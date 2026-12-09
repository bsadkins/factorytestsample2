#!/usr/bin/env python3
"""Stdio to HTTPS bridge for the Case Insights MCP server.

Kiro, Claude Desktop and other MCP clients launch local servers as a subprocess and speak
newline-delimited JSON-RPC 2.0 over stdin and stdout. The Case Insights MCP API is an API Gateway
REST API protected by IAM authentication, so every request must be signed with AWS Signature
Version 4. This bridge reads each message from stdin, signs it with the local AWS credentials
(the default credential chain, or ``AWS_PROFILE``) and POSTs it to ``MCP_SERVER_URL``. Responses
are written to stdout, one per line. Logs go to stderr only, because stdout carries the protocol.

Environment variables:
    MCP_SERVER_URL      The ``McpServerUrl`` output of ``CaseInsightsMcpStack-<uniqueId>``.
    AWS_REGION          Region of the API (falls back to ``AWS_DEFAULT_REGION`` or the URL host).
    AWS_PROFILE         Optional named profile for the credentials.
    MCP_TIMEOUT_SECONDS Optional HTTP timeout in seconds (default 35).
    MCP_CLIENT_LOG_LEVEL Optional log level for stderr (default WARNING).

Only the standard library and boto3/botocore are used.
"""

import argparse
import json
import logging
import os
import re
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Protocol, TextIO
from urllib.parse import urlsplit

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.exceptions import BotoCoreError, NoCredentialsError, ProfileNotFound

LOGGER = logging.getLogger("mcp_aws_client")

MAX_BODY_BYTES = 32 * 1024
DEFAULT_TIMEOUT_SECONDS = 35.0
DEFAULT_WORKERS = 4
SIGNING_SERVICE = "execute-api"
MAX_ERROR_BODY_BYTES = 64 * 1024

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
INTERNAL_ERROR = -32603
# Implementation-defined server errors (JSON-RPC reserves -32000 to -32099 for these).
HTTP_ERROR = -32000
AUTH_ERROR = -32001
THROTTLED_ERROR = -32002
SERVER_ERROR = -32003
NETWORK_ERROR = -32004
CREDENTIALS_ERROR = -32005

_REGION_FROM_HOST = re.compile(r"\.execute-api\.(?P<region>[a-z0-9-]+)\.amazonaws\.com(?:\.cn)?$")


class Credentials(Protocol):
    """The subset of botocore credentials that ``SigV4Auth`` needs."""

    access_key: str
    secret_key: str
    token: str | None


class HttpResponse(Protocol):
    """The subset of ``http.client.HTTPResponse`` the bridge reads."""

    status: int
    headers: Any

    def read(self, amt: int | None = ..., /) -> bytes: ...

    def __enter__(self) -> "HttpResponse": ...

    def __exit__(self, *args: object) -> None: ...


Opener = Callable[..., HttpResponse]
CredentialsProvider = Callable[[], Credentials]


class BridgeError(Exception):
    """A failure that becomes a JSON-RPC error response."""

    def __init__(self, code: int, message: str, data: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def region_from_url(url: str) -> str | None:
    """Return the Region embedded in an ``execute-api`` host name, if there is one."""
    match = _REGION_FROM_HOST.search(urlsplit(url).hostname or "")
    return match["region"] if match else None


def validate_url(url: str) -> str:
    """Return ``url`` if it is an HTTPS URL with a host, otherwise raise ``ValueError``."""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError(f"MCP_SERVER_URL must be an https:// URL, got {url!r}")
    return url


def error_response(request_id: Any, code: int, message: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 error response."""
    error: dict[str, Any] = {"code": code, "message": message}
    if data:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def boto3_credentials_provider(profile: str | None) -> CredentialsProvider:
    """Return a callable that yields current credentials from the default chain or ``profile``.

    The session is created once; refreshable credentials (SSO, assumed roles) are frozen per
    request so long-running editor sessions keep working after the credentials rotate.
    """
    session = boto3.session.Session(profile_name=profile or None)

    def provide() -> Credentials:
        credentials = session.get_credentials()
        if credentials is None:
            raise NoCredentialsError()
        frozen: Credentials = credentials.get_frozen_credentials()
        return frozen

    return provide


class McpBridge:
    """Forward JSON-RPC messages to the MCP API, signing each one with SigV4."""

    def __init__(
        self,
        url: str,
        region: str,
        credentials_provider: CredentialsProvider,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        opener: Opener | None = None,
    ) -> None:
        self.url = validate_url(url)
        self.region = region
        self.timeout = timeout
        self._credentials_provider = credentials_provider
        self._opener: Opener = opener or urllib.request.urlopen
        self._lock = threading.Lock()
        self._session_id: str | None = None
        self._protocol_version: str | None = None

    def signed_headers(self, body: bytes) -> dict[str, str]:
        """Return the HTTP headers for ``body``, including the SigV4 ``Authorization`` header."""
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        with self._lock:
            if self._session_id:
                headers["Mcp-Session-Id"] = self._session_id
            if self._protocol_version:
                headers["MCP-Protocol-Version"] = self._protocol_version
        try:
            credentials = self._credentials_provider()
        except (NoCredentialsError, ProfileNotFound) as exc:
            raise BridgeError(CREDENTIALS_ERROR, f"AWS credentials unavailable: {exc}") from exc
        except BotoCoreError as exc:
            raise BridgeError(CREDENTIALS_ERROR, f"Could not load AWS credentials: {exc}") from exc
        request = AWSRequest(method="POST", url=self.url, data=body, headers=headers)
        SigV4Auth(credentials, SIGNING_SERVICE, self.region).add_auth(request)
        return {str(name): str(value) for name, value in request.headers.items()}

    def post(self, body: bytes) -> tuple[int, bytes, Any]:
        """POST ``body`` and return ``(status, response body, headers)``. HTTP errors are returned too."""
        request = urllib.request.Request(self.url, data=body, headers=self.signed_headers(body), method="POST")  # noqa: S310 - scheme checked in validate_url
        try:
            with self._opener(request, timeout=self.timeout) as response:
                return int(response.status), response.read(), response.headers
        except urllib.error.HTTPError as exc:
            payload = exc.read(MAX_ERROR_BODY_BYTES) if exc.fp is not None else b""
            return int(exc.code), payload, exc.headers
        except TimeoutError as exc:
            raise BridgeError(NETWORK_ERROR, f"Timed out after {self.timeout:g}s waiting for the MCP server") from exc
        except urllib.error.URLError as exc:
            raise BridgeError(NETWORK_ERROR, f"Could not reach the MCP server: {exc.reason}") from exc
        except OSError as exc:
            raise BridgeError(NETWORK_ERROR, f"Network error contacting the MCP server: {exc}") from exc

    def _remember_session(self, message: dict[str, Any], headers: Any, decoded: Any) -> None:
        session_id = headers.get("Mcp-Session-Id") if headers is not None else None
        with self._lock:
            if session_id:
                self._session_id = str(session_id)
            if message.get("method") == "initialize" and isinstance(decoded, dict):
                result = decoded.get("result")
                if isinstance(result, dict) and isinstance(result.get("protocolVersion"), str):
                    self._protocol_version = result["protocolVersion"]

    def forward(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """Send one JSON-RPC message and return the response, or ``None`` for notifications."""
        is_notification = "id" not in message
        request_id = message.get("id")
        body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            if len(body) > MAX_BODY_BYTES:
                raise BridgeError(
                    INVALID_REQUEST,
                    f"Request body is {len(body)} bytes; the MCP server accepts at most {MAX_BODY_BYTES} bytes (32 KB)",
                )
            status, payload, headers = self.post(body)
            response = self._interpret(request_id, status, payload)
            self._remember_session(message, headers, response)
        except BridgeError as exc:
            LOGGER.warning("Request %r failed: %s", request_id, exc.message)
            response = None if is_notification else error_response(request_id, exc.code, exc.message, exc.data)
        if is_notification:
            return None
        return response

    def _interpret(self, request_id: Any, status: int, payload: bytes) -> dict[str, Any] | None:
        decoded: Any = None
        if payload.strip():
            try:
                decoded = json.loads(payload)
            except (json.JSONDecodeError, UnicodeDecodeError):
                decoded = None
        if (
            isinstance(decoded, dict)
            and decoded.get("jsonrpc") == "2.0"
            and ("result" in decoded or "error" in decoded)
        ):
            if decoded.get("id") is None and request_id is not None:
                # The server answers body-level errors (oversized, unparsable) with a null id.
                decoded["id"] = request_id
            return decoded
        if 200 <= status < 300:
            if not payload.strip():
                return None
            raise BridgeError(INTERNAL_ERROR, f"MCP server returned a non-JSON-RPC response (HTTP {status})")
        raise _http_error(status, decoded)

    def handle_line(self, line: str) -> str | None:
        """Process one line from stdin and return the line to write to stdout, if any."""
        text = line.strip()
        if not text:
            return None
        try:
            message = json.loads(text)
        except json.JSONDecodeError:
            LOGGER.warning("Ignoring a line that is not valid JSON")
            return _serialise(error_response(None, PARSE_ERROR, "Parse error"))
        if isinstance(message, list):
            if not message:
                return _serialise(error_response(None, INVALID_REQUEST, "Empty batch"))
            responses = [self._forward_any(item) for item in message]
            kept = [item for item in responses if item is not None]
            return _serialise(kept) if kept else None
        response = self._forward_any(message)
        return _serialise(response) if response is not None else None

    def _forward_any(self, message: Any) -> dict[str, Any] | None:
        if not isinstance(message, dict):
            return error_response(None, INVALID_REQUEST, "Invalid Request")
        return self.forward(message)


def _http_error(status: int, decoded: Any) -> BridgeError:
    data: dict[str, Any] = {"httpStatus": status}
    detail = decoded.get("message") if isinstance(decoded, dict) else None
    if isinstance(detail, str):
        data["detail"] = detail
    if status in {401, 403}:
        return BridgeError(
            AUTH_ERROR,
            f"Not authorised (HTTP {status}): check the AWS credentials, Region and that your principal is "
            "listed in mcpAllowedPrincipals",
            data,
        )
    if status == 429:
        return BridgeError(THROTTLED_ERROR, "Throttled by the MCP API (HTTP 429); retry later", data)
    if status == 413:
        return BridgeError(INVALID_REQUEST, "Request body too large for the MCP API (HTTP 413)", data)
    if status >= 500:
        return BridgeError(SERVER_ERROR, f"MCP server error (HTTP {status})", data)
    return BridgeError(HTTP_ERROR, f"Unexpected HTTP {status} from the MCP API", data)


def _serialise(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def run(bridge: McpBridge, stdin: TextIO, stdout: TextIO, *, workers: int = DEFAULT_WORKERS) -> None:
    """Read messages from ``stdin`` until EOF and write responses to ``stdout``.

    Requests are forwarded concurrently (up to ``workers`` at a time) so a slow Athena query does
    not hold up a ``ping``. JSON-RPC responses carry their request id, so order does not matter.
    """
    write_lock = threading.Lock()

    def process(line: str) -> None:
        try:
            output = bridge.handle_line(line)
        except Exception:
            LOGGER.exception("Unexpected error while handling a message")
            output = _serialise(error_response(None, INTERNAL_ERROR, "Internal error in mcp_aws_client"))
        if output is not None:
            with write_lock:
                stdout.write(output + "\n")
                stdout.flush()

    with ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="mcp") as pool:
        for line in iter(stdin.readline, ""):
            pool.submit(process, line)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse command-line options; each one defaults to its environment variable."""
    parser = argparse.ArgumentParser(
        description="Bridge MCP stdio to the IAM-authenticated Case Insights MCP API, signing requests with SigV4.",
    )
    parser.add_argument("--url", default=os.environ.get("MCP_SERVER_URL"), help="MCP endpoint (env MCP_SERVER_URL)")
    parser.add_argument(
        "--region",
        default=os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION"),
        help="signing Region (env AWS_REGION; defaults to the Region in the URL host)",
    )
    parser.add_argument("--profile", default=os.environ.get("AWS_PROFILE"), help="AWS named profile (env AWS_PROFILE)")
    parser.add_argument(
        "--timeout",
        type=float,
        default=float(os.environ.get("MCP_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)),
        help="HTTP timeout in seconds (env MCP_TIMEOUT_SECONDS, default %(default)s)",
    )
    parser.add_argument(
        "--workers", type=int, default=DEFAULT_WORKERS, help="maximum concurrent requests (default %(default)s)"
    )
    parser.add_argument(
        "--log-level",
        default=os.environ.get("MCP_CLIENT_LOG_LEVEL", "WARNING"),
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="stderr log level (env MCP_CLIENT_LOG_LEVEL, default %(default)s)",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point. Returns the process exit code."""
    args = parse_args(argv)
    logging.basicConfig(stream=sys.stderr, level=args.log_level, format="%(asctime)s %(levelname)s %(message)s")
    if not args.url:
        LOGGER.error("Set MCP_SERVER_URL (or --url) to the McpServerUrl stack output")
        return 2
    try:
        url = validate_url(args.url)
    except ValueError as exc:
        LOGGER.error("%s", exc)
        return 2
    region = args.region or region_from_url(url)
    if not region:
        LOGGER.error("Set AWS_REGION (or --region) to the Region of the MCP API")
        return 2
    try:
        provider = boto3_credentials_provider(args.profile)
    except ProfileNotFound as exc:
        LOGGER.error("%s", exc)
        return 2
    bridge = McpBridge(url, region, provider, timeout=args.timeout)
    LOGGER.info("Forwarding MCP stdio to %s (Region %s)", url, region)
    try:
        run(bridge, sys.stdin, sys.stdout, workers=args.workers)
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
