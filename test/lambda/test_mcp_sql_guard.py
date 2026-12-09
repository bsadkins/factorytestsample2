import pytest
from mcp_server.sql_guard import MAX_SQL_CHARS, SqlRejectedError, sql_literal, validate_sql


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT * FROM case_summary", "SELECT * FROM case_summary"),
        ("  select count(*) from case_summary ;  ", "select count(*) from case_summary"),
        ("SELECT 1;;", "SELECT 1"),
        ("WITH x AS (SELECT 1 AS n) SELECT n FROM x", "WITH x AS (SELECT 1 AS n) SELECT n FROM x"),
        ("SHOW TABLES", "SHOW TABLES"),
        ("SHOW CREATE TABLE case_summary", "SHOW CREATE TABLE case_summary"),
        ("DESCRIBE case_summary", "DESCRIBE case_summary"),
        ("SELECT * FROM t WHERE subject LIKE '%delete%'", "SELECT * FROM t WHERE subject LIKE '%delete%'"),
        ("SELECT 'it''s; DROP TABLE x' AS s", "SELECT 'it''s; DROP TABLE x' AS s"),
        ('SELECT "update", "a""b" FROM t', 'SELECT "update", "a""b" FROM t'),
        ("SELECT `insert` FROM t", "SELECT `insert` FROM t"),
        ("SELECT 1 -- DROP TABLE x", "SELECT 1"),
        ("SELECT 1 /* ; DELETE FROM t */ FROM t", "SELECT 1 /* ; DELETE FROM t */ FROM t"),
        ("-- leading comment\nSELECT 1", "-- leading comment\nSELECT 1"),
    ],
)
def test_allowed_statements(sql, expected):
    assert validate_sql(sql) == expected


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("", "empty"),
        ("   ", "empty"),
        (None, "empty"),
        ("SELECT " + "1" * MAX_SQL_CHARS, "longer than"),
        ("INSERT INTO case_summary VALUES (1)", "Only SELECT"),
        ("DROP TABLE case_summary", "Only SELECT"),
        ("drop table case_summary", "Only SELECT"),
        ("DELETE FROM case_summary", "Only SELECT"),
        ("UPDATE case_summary SET x = 1", "Only SELECT"),
        ("CREATE TABLE x AS SELECT * FROM case_summary", "Only SELECT"),
        ("ALTER TABLE case_summary ADD COLUMNS (x string)", "Only SELECT"),
        ("MSCK REPAIR TABLE case_summary", "Only SELECT"),
        ("EXPLAIN SELECT 1", "Only SELECT"),
        ("UNLOAD (SELECT 1) TO 's3://bucket/' WITH (format = 'CSV')", "Only SELECT"),
        ("SELECT 1; DROP TABLE case_summary", "single statement"),
        ("SELECT 1; SELECT 2", "single statement"),
        ("SELECT 1 /* x */; DROP TABLE t", "single statement"),
        ("/* SELECT */ DROP TABLE case_summary", "Only SELECT"),
        ("-- SELECT\nDROP TABLE case_summary", "Only SELECT"),
        ("SEL/**/ECT 1", "Only SELECT"),
        ("SELECT 1 /* unterminated", "Unterminated block comment"),
        ("SELECT 'unterminated", "Unterminated quoted"),
        ('SELECT "unterminated', "Unterminated quoted"),
        ("WITH x AS (SELECT 1) INSERT INTO t SELECT * FROM x", "INSERT"),
        ("SELECT * FROM t WHERE 1 = 1 UNION ALL SELECT * FROM (DELETE FROM t)", "DELETE"),
        ("SHOW CREATE TABLE t; DROP TABLE t", "single statement"),
        ("SELECT 1 FROM t\nCREATE TABLE z AS SELECT 1", "CREATE"),
        ("'' DROP TABLE t", "Only SELECT"),
        ("SELECT 1 /*/ DROP TABLE t", "Unterminated block comment"),
    ],
)
def test_rejected_statements(sql, reason):
    with pytest.raises(SqlRejectedError, match=reason):
        validate_sql(sql)


def test_sql_literal_escapes_quotes():
    assert sql_literal("O'Brien") == "'O''Brien'"
    assert sql_literal("plain") == "'plain'"


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT 1; -- note", "SELECT 1"),
        ("SELECT 1 -- note", "SELECT 1"),
        ("SELECT 1 /* trailing */ ;", "SELECT 1"),
        ("SELECT 1; /* a */ ; -- b", "SELECT 1"),
        ("SELECT ';' AS s; -- note", "SELECT ';' AS s"),
        ("SELECT 1 -- inline\nFROM t;", "SELECT 1 -- inline\nFROM t"),
    ],
)
def test_validate_sql_drops_trailing_comments_and_terminators(sql: str, expected: str) -> None:
    assert validate_sql(sql) == expected
