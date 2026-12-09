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


def _tokens(sql: str) -> list[tuple[str, str]]:
    """Split ``sql`` into ``(kind, text)`` tokens, where kind is ``code``, ``comment`` or ``quoted``."""
    tokens: list[tuple[str, str]] = []
    index = 0
    length = len(sql)
    code_start = 0

    def flush(end: int) -> None:
        if end > code_start:
            tokens.append(("code", sql[code_start:end]))

    while index < length:
        char = sql[index]
        pair = sql[index : index + 2]
        if pair == "--":
            flush(index)
            end = sql.find("\n", index)
            end = length if end == -1 else end
            tokens.append(("comment", sql[index:end]))
            index = code_start = end
        elif pair == "/*":
            flush(index)
            end = sql.find("*/", index + 2)
            if end == -1:
                raise SqlRejectedError("Unterminated block comment")
            tokens.append(("comment", sql[index : end + 2]))
            index = code_start = end + 2
        elif char in {"'", '"', "`"}:
            flush(index)
            start = index
            index += 1
            while True:
                if index >= length:
                    raise SqlRejectedError("Unterminated quoted string or identifier")
                if sql[index] == char:
                    if sql[index + 1 : index + 2] == char:
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            tokens.append(("quoted", sql[start:index]))
            code_start = index
        else:
            index += 1
    flush(length)
    return tokens


def _strip(sql: str) -> str:
    """Return ``sql`` with comments, string literals and quoted identifiers blanked out."""
    out: list[str] = []
    for kind, text in _tokens(sql):
        if kind == "code":
            out.append(text)
        elif kind == "comment":
            out.append(" ")
        else:
            out.append(" '' " if text[0] == "'" else ' "" ')
    return "".join(out)


def _without_trailing_terminators(sql: str) -> str:
    """Drop trailing semicolons, whitespace and comments, keeping everything before them verbatim."""
    tokens = _tokens(sql)
    while tokens:
        kind, text = tokens[-1]
        if kind == "comment":
            tokens.pop()
            continue
        if kind == "code":
            trimmed = text.rstrip(" \t\r\n;")
            if not trimmed:
                tokens.pop()
                continue
            tokens[-1] = (kind, trimmed)
        break
    return "".join(text for _, text in tokens).rstrip()


def validate_sql(sql: str) -> str:
    """Return the statement, without trailing semicolons or trailing comments, if it is allowed.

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
    return _without_trailing_terminators(statement)


def sql_literal(value: str) -> str:
    """Quote a validated value as a SQL string literal."""
    return "'" + value.replace("'", "''") + "'"
