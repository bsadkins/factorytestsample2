"""Read-only SQL allowlist for the ``query_athena`` tool.

Only one ``SELECT``, ``SHOW``, ``DESCRIBE`` or ``WITH`` statement is accepted. Keywords that can
change data or metadata are rejected anywhere in the statement. String literals and quoted
identifiers are removed before the keyword scan, so ``WHERE subject LIKE '%delete%'`` is allowed.
"""

import re

MAX_SQL_CHARS = 10_000
ALLOWED_FIRST_KEYWORDS = frozenset({"SELECT", "SHOW", "DESCRIBE", "WITH"})
FORBIDDEN_KEYWORDS = frozenset(
    {
        "INSERT",
        "UPDATE",
        "DELETE",
        "MERGE",
        "CREATE",
        "DROP",
        "ALTER",
        "TRUNCATE",
        "GRANT",
        "REVOKE",
        "UNLOAD",
        "MSCK",
        "REPAIR",
        "OPTIMIZE",
        "VACUUM",
        "CALL",
        "EXECUTE",
        "PREPARE",
        "DEALLOCATE",
        "USE",
        "SET",
        "RESET",
        "LOAD",
        "COMMIT",
        "ROLLBACK",
        "START",
    }
)

_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class SqlRejectedError(ValueError):
    """The statement is not allowed by the read-only allowlist."""


def _strip(sql: str) -> str:
    """Return ``sql`` with comments, string literals and quoted identifiers blanked out."""
    out: list[str] = []
    index = 0
    length = len(sql)
    while index < length:
        char = sql[index]
        pair = sql[index : index + 2]
        if pair == "--":
            end = sql.find("\n", index)
            index = length if end == -1 else end
            out.append(" ")
        elif pair == "/*":
            end = sql.find("*/", index + 2)
            if end == -1:
                raise SqlRejectedError("Unterminated block comment")
            index = end + 2
            out.append(" ")
        elif char in {"'", '"', "`"}:
            quote = char
            index += 1
            while True:
                if index >= length:
                    raise SqlRejectedError("Unterminated quoted string or identifier")
                if sql[index] == quote:
                    if sql[index + 1 : index + 2] == quote:
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            out.append(" '' " if quote == "'" else ' "" ')
        else:
            out.append(char)
            index += 1
    return "".join(out)


def validate_sql(sql: str) -> str:
    """Return the statement (trailing semicolon removed) if it is allowed.

    Raises:
        SqlRejectedError: with a user-facing reason when the statement is not allowed.
    """
    if not isinstance(sql, str) or not sql.strip():
        raise SqlRejectedError("SQL statement is empty")
    if len(sql) > MAX_SQL_CHARS:
        raise SqlRejectedError(f"SQL statement is longer than {MAX_SQL_CHARS} characters")
    statement = sql.strip()
    scrubbed = _strip(statement).strip()
    while scrubbed.endswith(";"):
        scrubbed = scrubbed[:-1].rstrip()
        statement = statement.rstrip().removesuffix(";").rstrip()
    if ";" in scrubbed:
        raise SqlRejectedError("Only a single statement is allowed")
    words = [word.upper() for word in _WORD.findall(scrubbed)]
    if not words or words[0] not in ALLOWED_FIRST_KEYWORDS:
        raise SqlRejectedError("Only SELECT, SHOW, DESCRIBE and WITH statements are allowed")
    forbidden = set(words) & FORBIDDEN_KEYWORDS
    if words[0] == "SHOW" and words[1:2] == ["CREATE"]:
        forbidden.discard("CREATE")
    if forbidden:
        raise SqlRejectedError(f"Statement contains forbidden keyword(s): {', '.join(sorted(forbidden))}")
    return statement


def sql_literal(value: str) -> str:
    """Quote a validated value as a SQL string literal."""
    return "'" + value.replace("'", "''") + "'"
