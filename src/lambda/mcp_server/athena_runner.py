"""Athena query execution inside the MCP Lambda's time budget."""

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from common.aws import get_client
from common.env import require_env

_IDENTIFIER = re.compile(r"^[a-z0-9_]{1,128}$")
TERMINAL_STATES = frozenset({"SUCCEEDED", "FAILED", "CANCELLED"})


class QueryFailedError(RuntimeError):
    """Athena reported the query as failed, cancelled or timed out."""


@dataclass(frozen=True)
class QueryResult:
    """Rows returned by Athena."""

    columns: list[str]
    rows: list[dict[str, str | None]]
    bytes_scanned: int
    truncated: bool
    query_execution_id: str


def table_reference() -> str:
    """Return the quoted ``"database"."table"`` reference from the environment."""
    database = require_env("GLUE_DATABASE")
    table = require_env("GLUE_TABLE")
    if not _IDENTIFIER.match(database) or not _IDENTIFIER.match(table):
        raise ValueError("GLUE_DATABASE and GLUE_TABLE must be lowercase identifiers")
    return f'"{database}"."{table}"'


def run_query(
    sql: str,
    *,
    max_rows: int = 1000,
    timeout_seconds: float = 25.0,
    poll_interval: float = 0.5,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> QueryResult:
    """Run ``sql`` in the Case Insights workgroup and return up to ``max_rows`` rows.

    The workgroup enforces the results location, KMS encryption and the bytes-scanned cutoff.
    """
    athena = get_client("athena")
    execution_id = athena.start_query_execution(
        QueryString=sql,
        WorkGroup=require_env("ATHENA_WORKGROUP"),
        QueryExecutionContext={"Database": require_env("GLUE_DATABASE")},
    )["QueryExecutionId"]
    deadline = clock() + timeout_seconds
    while True:
        execution = athena.get_query_execution(QueryExecutionId=execution_id)["QueryExecution"]
        state = execution["Status"]["State"]
        if state in TERMINAL_STATES:
            break
        if clock() >= deadline:
            athena.stop_query_execution(QueryExecutionId=execution_id)
            raise QueryFailedError(f"Query did not finish within {timeout_seconds:.0f} seconds and was stopped")
        sleep(poll_interval)
    if state != "SUCCEEDED":
        reason = execution["Status"].get("StateChangeReason", state)
        raise QueryFailedError(f"Query {state.lower()}: {reason}")

    columns: list[str] = []
    rows: list[dict[str, str | None]] = []
    truncated = False
    first_page = True
    paginator = athena.get_paginator("get_query_results")
    for page in paginator.paginate(QueryExecutionId=execution_id):
        result_set = page["ResultSet"]
        if not columns:
            columns = [column["Name"] for column in result_set["ResultSetMetadata"]["ColumnInfo"]]
        data_rows = result_set.get("Rows", [])
        if first_page and data_rows and _is_header(data_rows[0], columns):
            data_rows = data_rows[1:]
        first_page = False
        for row in data_rows:
            if len(rows) >= max_rows:
                truncated = True
                break
            values = [cell.get("VarCharValue") for cell in row.get("Data", [])]
            rows.append(dict(zip(columns, values, strict=False)))
        if truncated:
            break
    statistics: dict[str, Any] = execution.get("Statistics", {})
    return QueryResult(
        columns=columns,
        rows=rows,
        bytes_scanned=int(statistics.get("DataScannedInBytes", 0)),
        truncated=truncated,
        query_execution_id=execution_id,
    )


def _is_header(row: dict[str, Any], columns: list[str]) -> bool:
    return [cell.get("VarCharValue") for cell in row.get("Data", [])] == columns
