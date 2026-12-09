"""MCP tool definitions and implementations.

Every tool validates its arguments against its ``inputSchema`` before running. Filter values are
validated against strict patterns or enums before they are placed in SQL, and table names come
from the environment, never from callers.
"""

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from aws_lambda_powertools import Metrics

from common.bedrock import invoke_bedrock
from common.categories import LIFECYCLE_CATEGORIES, RCA_CATEGORIES, UNCLASSIFIED
from mcp_server.athena_runner import QueryResult, run_query, table_reference
from mcp_server.sql_guard import sql_literal, validate_sql
from mcp_server.validation import InvalidArgumentsError, validate_arguments

ANALYST_SYSTEM_PROMPT = (
    "You are an AWS operations analyst helping a customer move from reactive firefighting to proactive "
    "governance. Base your answer only on the data provided. Be concise, use British English and say so "
    "when the data is insufficient to answer."
)
MAX_CONTEXT_CHARS = 60_000

DATE_SCHEMA = {
    "type": "string",
    "pattern": r"\d{4}-\d{2}-\d{2}",
    "description": "Date in YYYY-MM-DD format (UTC), compared with the case creation time.",
}
FILTER_PROPERTIES: dict[str, Any] = {
    "start_date": {**DATE_SCHEMA, "description": "Include cases created on or after this date (YYYY-MM-DD)."},
    "end_date": {**DATE_SCHEMA, "description": "Include cases created on or before this date (YYYY-MM-DD)."},
    "account_id": {
        "type": "string",
        "pattern": r"\d{12}",
        "description": "Filter to one 12-digit account ID.",
    },
    "service_code": {
        "type": "string",
        "pattern": r"[a-z0-9-]{1,64}",
        "description": "Filter to one AWS Support service code, for example amazon-elastic-compute-cloud-linux.",
    },
    "severity": {
        "type": "string",
        "enum": ["low", "normal", "high", "urgent", "critical"],
        "description": "Filter to one case severity code.",
    },
}
RCA_ENUM = [*RCA_CATEGORIES, UNCLASSIFIED]
LIFECYCLE_ENUM = [*LIFECYCLE_CATEGORIES, UNCLASSIFIED]


class ToolError(RuntimeError):
    """A tool failed in a way that should be reported to the caller as a tool error."""


@dataclass(frozen=True)
class Tool:
    """One MCP tool."""

    name: str
    description: str
    input_schema: dict[str, Any]
    run: Callable[[dict[str, Any], "ToolContext"], dict[str, Any]]


@dataclass
class ToolContext:
    """Per-request execution budget, and where Bedrock usage metrics are recorded."""

    deadline: float
    metrics: Metrics | None = None

    def remaining(self) -> float:
        """Seconds left before the API Gateway integration timeout."""
        return max(1.0, self.deadline - time.monotonic())


def _schema(properties: Mapping[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": dict(properties),
        "required": required or [],
        "additionalProperties": False,
    }


def _parse_date(value: str, name: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise InvalidArgumentsError(f"{name} is not a valid date") from exc


# try() turns a malformed timeCreated into NULL, so one bad record cannot fail a whole query.
CASE_TIMESTAMP = "try(from_iso8601_timestamp(timecreated))"


def build_where(args: Mapping[str, Any], extra: Mapping[str, str] | None = None) -> str:
    """Build a ``WHERE`` clause from validated filter arguments."""
    clauses: list[str] = []
    timestamp = CASE_TIMESTAMP
    start = _parse_date(args["start_date"], "start_date") if args.get("start_date") else None
    end = _parse_date(args["end_date"], "end_date") if args.get("end_date") else None
    if start and end and start > end:
        raise InvalidArgumentsError("start_date must be on or before end_date")
    if start:
        clauses.append(f"{timestamp} >= from_iso8601_timestamp({sql_literal(start.isoformat() + 'T00:00:00Z')})")
    if end:
        next_day = (end + timedelta(days=1)).isoformat()
        clauses.append(f"{timestamp} < from_iso8601_timestamp({sql_literal(next_day + 'T00:00:00Z')})")
    columns = {
        "account_id": "account_number",
        "service_code": "servicecode",
        "severity": "severitycode",
        "rca_category": "rca_category",
        "lifecycle_category": "lifecycle_category",
        **(extra or {}),
    }
    for argument, column in columns.items():
        if args.get(argument):
            clauses.append(f"{column} = {sql_literal(str(args[argument]))}")
    return ("WHERE " + " AND ".join(clauses)) if clauses else ""


def _query(sql: str, ctx: ToolContext, max_rows: int = 1000) -> QueryResult:
    return run_query(sql, max_rows=max_rows, timeout_seconds=ctx.remaining())


def _int(value: str | None) -> int:
    return int(value) if value not in (None, "") else 0


def query_athena(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """Run a read-only SQL statement."""
    statement = validate_sql(args["sql"])
    result = _query(statement, ctx, max_rows=args["max_rows"])
    return {
        "columns": result.columns,
        "rows": result.rows,
        "row_count": len(result.rows),
        "truncated": result.truncated,
        "bytes_scanned": result.bytes_scanned,
    }


def analyze_with_bedrock(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """Send a free-form analysis prompt (with optional data) to the approved model."""
    prompt = args["prompt"]
    if args.get("context"):
        prompt = f"{prompt}\n\n<data>\n{args['context']}\n</data>"
    response = invoke_bedrock(prompt, system=ANALYST_SYSTEM_PROMPT, temperature=0.2, metrics=ctx.metrics)
    return {"analysis": response.text, "model_id": response.model_id}


def get_case_summary(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """Return the RCA category distribution for the filtered cases."""
    sql = (
        "SELECT rca_category, count(*) AS case_count, "
        "round(100.0 * count(*) / sum(count(*)) OVER (), 1) AS percentage "
        f"FROM {table_reference()} {build_where(args)} "
        "GROUP BY rca_category ORDER BY case_count DESC"
    )
    rows = _query(sql, ctx).rows
    distribution = [
        {
            "rca_category": row["rca_category"],
            "case_count": _int(row["case_count"]),
            "percentage": row["percentage"],
        }
        for row in rows
    ]
    return {"total_cases": sum(item["case_count"] for item in distribution), "rca_distribution": distribution}


def analyze_case_summaries(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """Ask the model to analyse the case summaries in a date range."""
    sql = (
        "SELECT displayid, servicecode, severitycode, timecreated, rca_category, lifecycle_category, case_summary "
        f"FROM {table_reference()} {build_where(args)} "
        f"ORDER BY timecreated DESC LIMIT {int(args['max_cases'])}"
    )
    rows = _query(sql, ctx, max_rows=int(args["max_cases"])).rows
    if not rows:
        return {"case_count": 0, "analysis": "No processed cases match the filters."}
    lines: list[str] = []
    used = 0
    for row in rows:
        line = (
            f"- {str(row.get('timecreated') or '')[:10]} | {row.get('servicecode')} | {row.get('severitycode')} | "
            f"RCA: {row.get('rca_category')} | Lifecycle: {row.get('lifecycle_category')} | {row.get('case_summary')}"
        )
        if used + len(line) > MAX_CONTEXT_CHARS:
            break
        lines.append(line)
        used += len(line)
    prompt = (
        f"{args['question']}\n\nThe data below lists {len(lines)} resolved AWS Support cases created between "
        f"{args['start_date']} and {args['end_date']}, one per line: date | service | severity | RCA category | "
        f"lifecycle category | summary.\n\n<cases>\n" + "\n".join(lines) + "\n</cases>"
    )
    response = invoke_bedrock(prompt, system=ANALYST_SYSTEM_PROMPT, temperature=0.2, metrics=ctx.metrics)
    return {"case_count": len(lines), "analysis": response.text, "model_id": response.model_id}


def get_temporal_patterns(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """Return day-of-week, week-of-month and monthly case counts in one CTE query."""
    sql = (
        f"WITH parsed AS (SELECT {CASE_TIMESTAMP} AS ts FROM {table_reference()} {build_where(args)}), "
        "cases AS (SELECT ts FROM parsed WHERE ts IS NOT NULL) "
        "SELECT 'day_of_week' AS dimension, CAST(day_of_week(ts) AS varchar) AS bucket, "
        "date_format(ts, '%W') AS label, count(*) AS case_count FROM cases GROUP BY 2, 3 "
        "UNION ALL "
        "SELECT 'week_of_month', CAST(((day(ts) - 1) / 7) + 1 AS varchar), "
        "'Week ' || CAST(((day(ts) - 1) / 7) + 1 AS varchar), count(*) FROM cases GROUP BY 2, 3 "
        "UNION ALL "
        "SELECT 'monthly_trend', date_format(ts, '%Y-%m'), date_format(ts, '%Y-%m'), count(*) "
        "FROM cases GROUP BY 2, 3"
    )
    grouped: dict[str, list[dict[str, Any]]] = {"day_of_week": [], "week_of_month": [], "monthly_trend": []}
    for row in _query(sql, ctx).rows:
        dimension = str(row["dimension"])
        if dimension in grouped:
            grouped[dimension].append(
                {"bucket": row["bucket"], "label": row["label"], "case_count": _int(row["case_count"])}
            )
    for items in grouped.values():
        items.sort(key=lambda item: str(item["bucket"]).zfill(7))
    total = sum(item["case_count"] for item in grouped["day_of_week"])
    busiest = max(grouped["day_of_week"], key=lambda item: item["case_count"], default=None)
    return {
        "total_cases": total,
        **grouped,
        "busiest_day": busiest["label"] if busiest else None,
        "busiest_day_share": round(100.0 * busiest["case_count"] / total, 1) if busiest and total else None,
        "timezone": "UTC",
    }


def _distribution_with_top(
    category_column: str, top_columns: list[str], args: dict[str, Any], ctx: ToolContext
) -> list[dict[str, Any]]:
    where = build_where(args)
    ctes = [
        f"filtered AS (SELECT * FROM {table_reference()} {where})",
        f"totals AS (SELECT {category_column} AS category, count(*) AS case_count FROM filtered "
        f"GROUP BY {category_column})",
    ]
    selects = [
        "t.category",
        "t.case_count",
        "round(100.0 * t.case_count / sum(t.case_count) OVER (), 1) AS percentage",
    ]
    joins = []
    for index, column in enumerate(top_columns):
        ctes.append(
            f"ranked{index} AS (SELECT {category_column} AS category, coalesce({column}, 'unknown') AS value, "
            f"count(*) AS n, row_number() OVER (PARTITION BY {category_column} ORDER BY count(*) DESC) AS rn "
            f"FROM filtered GROUP BY {category_column}, coalesce({column}, 'unknown'))"
        )
        ctes.append(
            f"top{index} AS (SELECT category, array_join(array_agg(value || ' (' || CAST(n AS varchar) || ')' "
            f"ORDER BY n DESC), ', ') AS top_values FROM ranked{index} WHERE rn <= 3 GROUP BY category)"
        )
        selects.append(f"top{index}.top_values AS top_{column}")
        joins.append(f"LEFT JOIN top{index} ON t.category = top{index}.category")
    sql = (
        "WITH "
        + ", ".join(ctes)
        + " SELECT "
        + ", ".join(selects)
        + " FROM totals t "
        + " ".join(joins)
        + " ORDER BY t.case_count DESC"
    )
    return [{**row, "case_count": _int(row.get("case_count"))} for row in _query(sql, ctx).rows]


def _examples(category_column: str, reason_column: str, args: dict[str, Any], ctx: ToolContext) -> list[dict[str, Any]]:
    sql = (
        f"WITH ranked AS (SELECT {category_column} AS category, displayid, servicecode, {reason_column} AS reason, "
        f"row_number() OVER (PARTITION BY {category_column} ORDER BY timecreated DESC) AS rn "
        f"FROM {table_reference()} {build_where(args)}) "
        "SELECT category, displayid, servicecode, reason FROM ranked WHERE rn <= 2 ORDER BY category"
    )
    return list(_query(sql, ctx).rows)


def get_rca_analysis(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """Return RCA categories with counts, share and top services, plus optional example reasons."""
    result: dict[str, Any] = {"rca_categories": _distribution_with_top("rca_category", ["servicecode"], args, ctx)}
    if args.get("include_examples"):
        result["examples"] = _examples("rca_category", "rca_reason", args, ctx)
    return result


def get_lifecycle_analysis(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """Return lifecycle categories with counts, share, top services and top RCA categories."""
    result: dict[str, Any] = {
        "lifecycle_categories": _distribution_with_top("lifecycle_category", ["servicecode", "rca_category"], args, ctx)
    }
    if args.get("include_examples"):
        result["examples"] = _examples("lifecycle_category", "lifecycle_reason", args, ctx)
    return result


def get_service_trends(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """Return case counts by service, period and RCA category."""
    granularity = args["granularity"]
    sql = (
        f"WITH filtered AS (SELECT coalesce(servicecode, 'unknown') AS service_code, rca_category, "
        f"date_trunc('{granularity}', {CASE_TIMESTAMP}) AS period "
        f"FROM {table_reference()} {build_where(args)}) "
        "SELECT service_code, CAST(CAST(period AS date) AS varchar) AS period, rca_category, count(*) AS case_count "
        "FROM filtered WHERE period IS NOT NULL GROUP BY 1, 2, 3 ORDER BY 2, 4 DESC"
    )
    rows = _query(sql, ctx, max_rows=args["limit"])
    trends: list[dict[str, Any]] = [{**row, "case_count": _int(row.get("case_count"))} for row in rows.rows]
    totals: dict[str, int] = {}
    for item in trends:
        service = str(item["service_code"])
        totals[service] = totals.get(service, 0) + int(item["case_count"])
    top_services = sorted(totals.items(), key=lambda pair: pair[1], reverse=True)[:10]
    return {
        "granularity": granularity,
        "trends": trends,
        "truncated": rows.truncated,
        "top_services": [{"service_code": name, "case_count": count} for name, count in top_services],
    }


_EXAMPLES = {
    "type": "boolean",
    "default": False,
    "description": "Include up to two example reasons per category.",
}

TOOLS: dict[str, Tool] = {
    tool.name: tool
    for tool in [
        Tool(
            "query_athena",
            "Run a read-only SQL query (SELECT, SHOW, DESCRIBE or WITH only) against the case_summary table "
            "in Amazon Athena. Columns: caseid, displayid, subject, servicecode, categorycode, severitycode, "
            "submittedby, timecreated (ISO 8601 string), case_retrieval_date, case_summary, rca_category, "
            "rca_reason, rca_retrieval_date, lifecycle_category, lifecycle_reason, lifecycle_retrieval_date, "
            "model_id, prompt_version, and partitions account_number and case_number.",
            _schema(
                {
                    "sql": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 10000,
                        "description": "SQL statement.",
                    },
                    "max_rows": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 100},
                },
                ["sql"],
            ),
            query_athena,
        ),
        Tool(
            "analyze_with_bedrock",
            "Send an analysis prompt, with optional supporting data, to the approved Amazon Bedrock model.",
            _schema(
                {
                    "prompt": {"type": "string", "minLength": 1, "maxLength": 8000},
                    "context": {
                        "type": "string",
                        "maxLength": 20000,
                        "description": "Optional data to analyse.",
                    },
                },
                ["prompt"],
            ),
            analyze_with_bedrock,
        ),
        Tool(
            "get_case_summary",
            "Get the distribution of cases by RCA category, with optional date, account, service and severity "
            "filters. Use it for questions such as 'what is our top RCA category this quarter?'.",
            _schema(FILTER_PROPERTIES),
            get_case_summary,
        ),
        Tool(
            "analyze_case_summaries",
            "Summarise and analyse the case summaries in a date range with Amazon Bedrock, for example "
            "'summarise last month's cases'.",
            _schema(
                {
                    **FILTER_PROPERTIES,
                    "question": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 2000,
                        "default": "Summarise the main themes, recurring root causes, most affected services "
                        "and the preventive practices worth investing in.",
                    },
                    "max_cases": {"type": "integer", "minimum": 1, "maximum": 200, "default": 100},
                },
                ["start_date", "end_date"],
            ),
            analyze_case_summaries,
        ),
        Tool(
            "get_temporal_patterns",
            "Get case counts by day of week, week of month and month (UTC) to spot clustering, for example "
            "'are incidents clustering on Mondays?'.",
            _schema(
                {**FILTER_PROPERTIES, "rca_category": {"type": "string", "enum": RCA_ENUM}},
            ),
            get_temporal_patterns,
        ),
        Tool(
            "get_rca_analysis",
            "Get RCA categories with case counts, percentages and the top services for each.",
            _schema(
                {
                    **FILTER_PROPERTIES,
                    "rca_category": {"type": "string", "enum": RCA_ENUM},
                    "include_examples": _EXAMPLES,
                }
            ),
            get_rca_analysis,
        ),
        Tool(
            "get_lifecycle_analysis",
            "Get resilience lifecycle categories (the practices that would have prevented cases) with counts, "
            "percentages, top services and top RCA categories.",
            _schema(
                {
                    **FILTER_PROPERTIES,
                    "lifecycle_category": {"type": "string", "enum": LIFECYCLE_ENUM},
                    "include_examples": _EXAMPLES,
                }
            ),
            get_lifecycle_analysis,
        ),
        Tool(
            "get_service_trends",
            "Get case counts by service, period and RCA category, for example 'which services drive most of "
            "our cases?'.",
            _schema(
                {
                    **FILTER_PROPERTIES,
                    "rca_category": {"type": "string", "enum": RCA_ENUM},
                    "granularity": {"type": "string", "enum": ["day", "week", "month"], "default": "month"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 500},
                }
            ),
            get_service_trends,
        ),
    ]
}


def list_tools() -> list[dict[str, Any]]:
    """Return the ``tools/list`` payload."""
    return [
        {"name": tool.name, "description": tool.description, "inputSchema": tool.input_schema}
        for tool in TOOLS.values()
    ]


def call_tool(name: str, arguments: Any, ctx: ToolContext) -> dict[str, Any]:
    """Validate arguments and run the named tool.

    Raises:
        KeyError: unknown tool.
        InvalidArgumentsError: arguments do not match the schema.
    """
    tool = TOOLS[name]
    return tool.run(validate_arguments(arguments, tool.input_schema), ctx)
