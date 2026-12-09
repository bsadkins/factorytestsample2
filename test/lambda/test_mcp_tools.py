import time

import pytest
from mcp_server import tools
from mcp_server.athena_runner import QueryResult
from mcp_server.sql_guard import SqlRejectedError
from mcp_server.validation import InvalidArgumentsError

from common.categories import LIFECYCLE_CATEGORIES, RCA_CATEGORIES, UNCLASSIFIED

TABLE = '"case_insights_test"."case_summary"'


class FakeAthena:
    """Replaces ``run_query``: records each statement and returns queued row sets."""

    def __init__(self) -> None:
        self.results: list[list[dict]] = []
        self.calls: list[dict] = []
        self.truncated = False

    def queue(self, *row_sets: list[dict]) -> "FakeAthena":
        self.results.extend(row_sets)
        return self

    def __call__(self, sql: str, *, max_rows: int = 1000, timeout_seconds: float = 25.0) -> QueryResult:
        self.calls.append({"sql": sql, "max_rows": max_rows, "timeout": timeout_seconds})
        rows = self.results.pop(0) if self.results else []
        columns = list(rows[0]) if rows else []
        return QueryResult(columns, rows, 1234, self.truncated, "qid")

    @property
    def sql(self) -> str:
        return self.calls[-1]["sql"]


@pytest.fixture
def athena(monkeypatch) -> FakeAthena:
    fake = FakeAthena()
    monkeypatch.setattr(tools, "run_query", fake)
    return fake


@pytest.fixture
def ctx() -> tools.ToolContext:
    return tools.ToolContext(deadline=time.monotonic() + 20)


def test_list_tools_exposes_the_eight_tools():
    listed = tools.list_tools()
    assert [tool["name"] for tool in listed] == [
        "query_athena",
        "analyze_with_bedrock",
        "get_case_summary",
        "analyze_case_summaries",
        "get_temporal_patterns",
        "get_rca_analysis",
        "get_lifecycle_analysis",
        "get_service_trends",
    ]
    for tool in listed:
        assert tool["description"]
        assert tool["inputSchema"]["type"] == "object"
        assert tool["inputSchema"]["additionalProperties"] is False


def test_category_enums_come_from_shared_categories():
    schemas = {tool["name"]: tool["inputSchema"] for tool in tools.list_tools()}
    assert schemas["get_rca_analysis"]["properties"]["rca_category"]["enum"] == [*RCA_CATEGORIES, UNCLASSIFIED]
    assert schemas["get_lifecycle_analysis"]["properties"]["lifecycle_category"]["enum"] == [
        *LIFECYCLE_CATEGORIES,
        UNCLASSIFIED,
    ]


def test_tool_context_remaining_has_a_floor():
    assert tools.ToolContext(deadline=time.monotonic() - 10).remaining() == 1.0
    assert 9 < tools.ToolContext(deadline=time.monotonic() + 10).remaining() <= 10


def test_build_where():
    where = tools.build_where(
        {
            "start_date": "2026-01-01",
            "end_date": "2026-03-31",
            "account_id": "222222222222",
            "service_code": "amazon-s3",
            "severity": "high",
            "rca_category": "Customer's Question",
        }
    )
    assert where == (
        "WHERE try(from_iso8601_timestamp(timecreated)) >= from_iso8601_timestamp('2026-01-01T00:00:00Z') "
        "AND try(from_iso8601_timestamp(timecreated)) < from_iso8601_timestamp('2026-04-01T00:00:00Z') "
        "AND account_number = '222222222222' AND servicecode = 'amazon-s3' AND severitycode = 'high' "
        "AND rca_category = 'Customer''s Question'"
    )
    assert tools.build_where({}) == ""
    assert tools.build_where({"x": "1"}, extra={"x": "col"}) == "WHERE col = '1'"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({"start_date": "2026-03-01", "end_date": "2026-02-01"}, "on or before"),
        ({"start_date": "2026-02-30"}, "start_date is not a valid date"),
        ({"end_date": "2026-13-01"}, "end_date is not a valid date"),
    ],
)
def test_build_where_rejects_bad_dates(args, message):
    with pytest.raises(InvalidArgumentsError, match=message):
        tools.build_where(args)


def test_call_tool_unknown_and_invalid(ctx):
    with pytest.raises(KeyError):
        tools.call_tool("drop_everything", {}, ctx)
    with pytest.raises(InvalidArgumentsError):
        tools.call_tool("get_case_summary", {"account_id": "12"}, ctx)
    with pytest.raises(InvalidArgumentsError):
        tools.call_tool("get_case_summary", {"table": "other"}, ctx)
    with pytest.raises(InvalidArgumentsError):
        tools.call_tool("get_rca_analysis", {"rca_category": "Made Up"}, ctx)


def test_query_athena(athena, ctx):
    athena.queue([{"n": "1"}])
    result = tools.call_tool("query_athena", {"sql": "SELECT 1 AS n;"}, ctx)
    assert result == {"columns": ["n"], "rows": [{"n": "1"}], "row_count": 1, "truncated": False, "bytes_scanned": 1234}
    assert athena.calls[0]["sql"] == "SELECT 1 AS n"
    assert athena.calls[0]["max_rows"] == 100
    assert 1 <= athena.calls[0]["timeout"] <= 20


def test_query_athena_rejects_writes_before_running(athena, ctx):
    with pytest.raises(SqlRejectedError):
        tools.call_tool("query_athena", {"sql": "DROP TABLE case_summary"}, ctx)
    assert athena.calls == []


def test_analyze_with_bedrock(fake_bedrock, ctx):
    fake_bedrock.queue("Most cases are throttling.")
    result = tools.call_tool("analyze_with_bedrock", {"prompt": "What stands out?", "context": "a,b\n1,2"}, ctx)
    assert result == {
        "analysis": "Most cases are throttling.",
        "model_id": "global.anthropic.claude-haiku-4-5-20251001-v1:0",
    }
    body = fake_bedrock.requests[0]["body"]
    assert body["system"] == tools.ANALYST_SYSTEM_PROMPT
    assert body["temperature"] == 0.2
    assert body["messages"][0]["content"][0]["text"] == "What stands out?\n\n<data>\na,b\n1,2\n</data>"


def test_analyze_with_bedrock_without_context(fake_bedrock, ctx):
    fake_bedrock.queue("ok")
    tools.call_tool("analyze_with_bedrock", {"prompt": "Hi"}, ctx)
    assert fake_bedrock.requests[0]["body"]["messages"][0]["content"][0]["text"] == "Hi"


def test_get_case_summary(athena, ctx):
    athena.queue(
        [
            {"rca_category": "Throttling", "case_count": "6", "percentage": "60.0"},
            {"rca_category": "Limit reached", "case_count": "4", "percentage": "40.0"},
            {"rca_category": "Unclassified", "case_count": "", "percentage": None},
        ]
    )
    result = tools.call_tool("get_case_summary", {"severity": "urgent"}, ctx)
    assert result["total_cases"] == 10
    assert result["rca_distribution"][0] == {"rca_category": "Throttling", "case_count": 6, "percentage": "60.0"}
    assert result["rca_distribution"][2]["case_count"] == 0
    assert f"FROM {TABLE} WHERE severitycode = 'urgent'" in athena.sql
    assert "GROUP BY rca_category" in athena.sql


def test_analyze_case_summaries_without_cases(athena, fake_bedrock, ctx):
    result = tools.call_tool("analyze_case_summaries", {"start_date": "2026-01-01", "end_date": "2026-01-31"}, ctx)
    assert result == {"case_count": 0, "analysis": "No processed cases match the filters."}
    assert fake_bedrock.requests == []
    assert "LIMIT 100" in athena.sql


def test_analyze_case_summaries(athena, fake_bedrock, ctx, monkeypatch):
    monkeypatch.setattr(tools, "MAX_CONTEXT_CHARS", 400)
    rows = [
        {
            "displayid": str(index),
            "servicecode": "amazon-s3",
            "severitycode": "low",
            "timecreated": "2026-01-05T10:00:00Z",
            "rca_category": "Customer Question",
            "lifecycle_category": "Training",
            "case_summary": "S" * 100,
        }
        for index in range(5)
    ]
    rows[0]["timecreated"] = None
    athena.queue(rows)
    fake_bedrock.queue("Themes: training.")
    result = tools.call_tool(
        "analyze_case_summaries",
        {"start_date": "2026-01-01", "end_date": "2026-01-31", "question": "Themes?", "max_cases": 5},
        ctx,
    )
    assert result["analysis"] == "Themes: training."
    assert result["case_count"] == 2
    prompt = fake_bedrock.requests[0]["body"]["messages"][0]["content"][0]["text"]
    assert prompt.startswith("Themes?\n\nThe data below lists 2 resolved AWS Support cases created between 2026-01-01")
    assert "- 2026-01-05 | amazon-s3 | low | RCA: Customer Question | Lifecycle: Training |" in prompt
    assert "-  | amazon-s3" in prompt
    assert athena.calls[0]["max_rows"] == 5


def test_analyze_case_summaries_requires_dates(ctx):
    with pytest.raises(InvalidArgumentsError, match="start_date, end_date"):
        tools.call_tool("analyze_case_summaries", {}, ctx)


def test_get_temporal_patterns(athena, ctx):
    athena.queue(
        [
            {"dimension": "day_of_week", "bucket": "2", "label": "Tuesday", "case_count": "3"},
            {"dimension": "day_of_week", "bucket": "1", "label": "Monday", "case_count": "7"},
            {"dimension": "week_of_month", "bucket": "1", "label": "Week 1", "case_count": "10"},
            {"dimension": "monthly_trend", "bucket": "2026-02", "label": "2026-02", "case_count": "4"},
            {"dimension": "monthly_trend", "bucket": "2026-01", "label": "2026-01", "case_count": "6"},
            {"dimension": "unexpected", "bucket": "x", "label": "x", "case_count": "1"},
        ]
    )
    result = tools.call_tool("get_temporal_patterns", {"rca_category": "Throttling"}, ctx)
    assert result["total_cases"] == 10
    assert [item["label"] for item in result["day_of_week"]] == ["Monday", "Tuesday"]
    assert [item["bucket"] for item in result["monthly_trend"]] == ["2026-01", "2026-02"]
    assert result["week_of_month"] == [{"bucket": "1", "label": "Week 1", "case_count": 10}]
    assert result["busiest_day"] == "Monday"
    assert result["busiest_day_share"] == 70.0
    assert result["timezone"] == "UTC"
    assert athena.sql.startswith("WITH parsed AS (SELECT try(from_iso8601_timestamp(timecreated)) AS ts")
    assert "cases AS (SELECT ts FROM parsed WHERE ts IS NOT NULL)" in athena.sql
    assert "rca_category = 'Throttling'" in athena.sql
    assert "day_of_week(ts)" in athena.sql


def test_get_temporal_patterns_with_no_data(athena, ctx):
    result = tools.call_tool("get_temporal_patterns", {}, ctx)
    assert result["total_cases"] == 0
    assert result["busiest_day"] is None
    assert result["busiest_day_share"] is None


def test_get_rca_analysis(athena, ctx):
    athena.queue(
        [{"category": "Throttling", "case_count": "5", "percentage": "100.0", "top_servicecode": "amazon-s3 (5)"}],
        [{"category": "Throttling", "displayid": "1", "servicecode": "amazon-s3", "reason": "Too many PUTs."}],
    )
    result = tools.call_tool("get_rca_analysis", {"include_examples": True, "account_id": "222222222222"}, ctx)
    assert result["rca_categories"] == [
        {"category": "Throttling", "case_count": 5, "percentage": "100.0", "top_servicecode": "amazon-s3 (5)"}
    ]
    assert result["examples"][0]["reason"] == "Too many PUTs."
    assert "LEFT JOIN top0" in athena.calls[0]["sql"]
    assert "account_number = '222222222222'" in athena.calls[0]["sql"]
    assert "rca_reason AS reason" in athena.calls[1]["sql"]


def test_get_rca_analysis_without_examples(athena, ctx):
    result = tools.call_tool("get_rca_analysis", {}, ctx)
    assert result == {"rca_categories": []}
    assert len(athena.calls) == 1


def test_get_lifecycle_analysis(athena, ctx):
    athena.queue([{"category": "Monitoring", "case_count": "2"}], [])
    result = tools.call_tool(
        "get_lifecycle_analysis", {"lifecycle_category": "Monitoring", "include_examples": True}, ctx
    )
    assert result == {"lifecycle_categories": [{"category": "Monitoring", "case_count": 2}], "examples": []}
    assert "top_rca_category" in athena.calls[0]["sql"]
    assert "lifecycle_category = 'Monitoring'" in athena.calls[0]["sql"]
    assert "lifecycle_reason AS reason" in athena.calls[1]["sql"]


def test_get_lifecycle_analysis_without_examples(athena, ctx):
    assert tools.call_tool("get_lifecycle_analysis", {}, ctx) == {"lifecycle_categories": []}


def test_get_service_trends(athena, ctx):
    athena.truncated = True
    athena.queue(
        [
            {"service_code": "amazon-s3", "period": "2026-01-01", "rca_category": "Throttling", "case_count": "2"},
            {"service_code": "amazon-ec2", "period": "2026-01-01", "rca_category": "ICE Error", "case_count": "5"},
            {"service_code": "amazon-s3", "period": "2026-02-01", "rca_category": "Throttling", "case_count": "4"},
        ]
    )
    result = tools.call_tool("get_service_trends", {"granularity": "week", "limit": 3}, ctx)
    assert result["granularity"] == "week"
    assert result["truncated"] is True
    assert result["trends"][1]["case_count"] == 5
    assert result["top_services"] == [
        {"service_code": "amazon-s3", "case_count": 6},
        {"service_code": "amazon-ec2", "case_count": 5},
    ]
    assert "date_trunc('week'" in athena.sql
    assert athena.calls[0]["max_rows"] == 3


def test_get_service_trends_rejects_unknown_granularity(ctx):
    with pytest.raises(InvalidArgumentsError, match="granularity"):
        tools.call_tool("get_service_trends", {"granularity": "year'); DROP"}, ctx)


def test_analyze_case_summaries_includes_all_rows_that_fit(athena, fake_bedrock, ctx):
    athena.queue([{"timecreated": "2026-01-05T10:00:00Z", "servicecode": "amazon-s3", "case_summary": "Short."}])
    fake_bedrock.queue("One case.")
    result = tools.call_tool("analyze_case_summaries", {"start_date": "2026-01-01", "end_date": "2026-01-31"}, ctx)
    assert result["case_count"] == 1
    prompt = fake_bedrock.requests[0]["body"]["messages"][0]["content"][0]["text"]
    assert prompt.startswith(tools.TOOLS["analyze_case_summaries"].input_schema["properties"]["question"]["default"])
