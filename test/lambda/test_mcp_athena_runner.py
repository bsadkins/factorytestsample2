import pytest
from mcp_server import athena_runner
from mcp_server.athena_runner import QueryFailedError, run_query, table_reference

EXECUTION_ID = "11111111-2222-3333-4444-555555555555"


def column_info(*names: str) -> dict:
    return {"ColumnInfo": [{"Name": name, "Type": "varchar"} for name in names]}


def row(*values: str | None) -> dict:
    return {"Data": [{"VarCharValue": value} if value is not None else {} for value in values]}


def execution(state: str, **extra) -> dict:
    status = {"State": state}
    if "reason" in extra:
        status["StateChangeReason"] = extra.pop("reason")
    return {"QueryExecution": {"QueryExecutionId": EXECUTION_ID, "Status": status, **extra}}


@pytest.fixture
def athena(stub_client):
    stubber = stub_client("athena")
    stubber.add_response(
        "start_query_execution",
        {"QueryExecutionId": EXECUTION_ID},
        {
            "QueryString": "SELECT 1",
            "WorkGroup": "CaseInsights-test",
            "QueryExecutionContext": {"Database": "case_insights_test"},
        },
    )
    return stubber


def test_table_reference(monkeypatch):
    assert table_reference() == '"case_insights_test"."case_summary"'
    monkeypatch.setenv("GLUE_TABLE", 'case_summary"; DROP')
    with pytest.raises(ValueError, match="lowercase identifiers"):
        table_reference()


def test_run_query_polls_until_success_and_pages_results(athena):
    athena.add_response("get_query_execution", execution("QUEUED"), {"QueryExecutionId": EXECUTION_ID})
    athena.add_response("get_query_execution", execution("RUNNING"), {"QueryExecutionId": EXECUTION_ID})
    athena.add_response(
        "get_query_execution",
        execution("SUCCEEDED", Statistics={"DataScannedInBytes": 2048}),
        {"QueryExecutionId": EXECUTION_ID},
    )
    athena.add_response(
        "get_query_results",
        {
            "ResultSet": {
                "Rows": [row("rca_category", "case_count"), row("Throttling", "4"), row("Limit reached", "2")],
                "ResultSetMetadata": column_info("rca_category", "case_count"),
            },
            "NextToken": "page-2",
        },
        {"QueryExecutionId": EXECUTION_ID},
    )
    athena.add_response(
        "get_query_results",
        {"ResultSet": {"Rows": [row(None, "1")], "ResultSetMetadata": column_info("rca_category", "case_count")}},
        {"QueryExecutionId": EXECUTION_ID, "NextToken": "page-2"},
    )
    sleeps: list[float] = []

    result = run_query("SELECT 1", sleep=sleeps.append, poll_interval=0.25)

    assert result.columns == ["rca_category", "case_count"]
    assert result.rows == [
        {"rca_category": "Throttling", "case_count": "4"},
        {"rca_category": "Limit reached", "case_count": "2"},
        {"rca_category": None, "case_count": "1"},
    ]
    assert result.bytes_scanned == 2048
    assert result.truncated is False
    assert result.query_execution_id == EXECUTION_ID
    assert sleeps == [0.25, 0.25]
    athena.assert_no_pending_responses()


def test_run_query_truncates_at_max_rows(athena):
    athena.add_response("get_query_execution", execution("SUCCEEDED"))
    athena.add_response(
        "get_query_results",
        {
            "ResultSet": {"Rows": [row("a"), row("1"), row("2"), row("3")], "ResultSetMetadata": column_info("a")},
            "NextToken": "more",
        },
    )
    result = run_query("SELECT 1", max_rows=2, sleep=lambda _: None)
    assert result.rows == [{"a": "1"}, {"a": "2"}]
    assert result.truncated is True
    assert result.bytes_scanned == 0
    athena.assert_no_pending_responses()


def test_run_query_keeps_first_row_when_it_is_not_a_header(athena):
    athena.add_response("get_query_execution", execution("SUCCEEDED"))
    athena.add_response(
        "get_query_results",
        {"ResultSet": {"Rows": [row("case_summary")], "ResultSetMetadata": column_info("tab_name")}},
    )
    assert run_query("SELECT 1", sleep=lambda _: None).rows == [{"tab_name": "case_summary"}]


def test_run_query_reports_bytes_scanned_cutoff(athena):
    athena.add_response(
        "get_query_execution",
        execution(
            "FAILED",
            reason="Query exhausted the bytes scanned limit of 10737418240 bytes set for the workgroup.",
        ),
    )
    with pytest.raises(QueryFailedError, match="Query failed: Query exhausted the bytes scanned limit"):
        run_query("SELECT 1", sleep=lambda _: None)


def test_run_query_reports_cancellation(athena):
    athena.add_response("get_query_execution", execution("CANCELLED"))
    with pytest.raises(QueryFailedError, match="Query cancelled: CANCELLED"):
        run_query("SELECT 1", sleep=lambda _: None)


def test_run_query_stops_query_after_timeout(athena):
    ticks = iter([0.0, 1.0, 6.0])
    athena.add_response("get_query_execution", execution("RUNNING"))
    athena.add_response("get_query_execution", execution("RUNNING"))
    athena.add_response("stop_query_execution", {}, {"QueryExecutionId": EXECUTION_ID})
    sleeps: list[float] = []
    with pytest.raises(QueryFailedError, match="did not finish within 5 seconds"):
        run_query("SELECT 1", timeout_seconds=5, sleep=sleeps.append, clock=lambda: next(ticks))
    assert sleeps == [0.5]
    athena.assert_no_pending_responses()


def test_terminal_states():
    assert {"SUCCEEDED", "FAILED", "CANCELLED"} == athena_runner.TERMINAL_STATES
