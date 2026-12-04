"""SQL verification.

Lets an LLM check a SQL query instead of guessing: is it valid for a given dialect, and
what does it actually return against a small schema + sample data?

- Syntax is checked with sqlglot for any supported dialect (postgres, mysql, sqlite,
  bigquery, snowflake, tsql, duckdb, ...).
- Execution runs in a throwaway in-memory SQLite database. Queries written for another
  dialect are transpiled to SQLite first. ATTACH, extension loading and PRAGMAs that touch
  the file system are blocked, and execution is time-limited.
"""

from __future__ import annotations

import sqlite3
import time
from collections import Counter
from typing import Any

import sqlglot
from sqlglot.errors import ErrorLevel, ParseError

_MAX_ROWS = 200
_TIMEOUT = 5.0
_DENIED = {sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH}
_SAFE_PRAGMAS = {"foreign_keys", "table_info", "index_list", "index_info", "foreign_key_list"}


def _authorizer(action: int, arg1: str | None, *_: Any) -> int:
    if action in _DENIED:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_PRAGMA and (arg1 or "").lower() not in _SAFE_PRAGMAS:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION and (arg1 or "").lower() in {"load_extension"}:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def check_sql_syntax(query: str, dialect: str = "sqlite") -> dict[str, Any]:
    """Parse `query` with sqlglot for `dialect`. Returns {valid, statements, errors}."""
    try:
        parsed = sqlglot.parse(query, read=dialect, error_level=ErrorLevel.RAISE)
    except ParseError as exc:
        errors = [
            {k: e.get(k) for k in ("description", "line", "col", "highlight") if e.get(k) is not None}
            for e in exc.errors
        ] or [{"description": str(exc)}]
        return {"valid": False, "statements": 0, "errors": errors}
    except (ValueError, sqlglot.errors.SqlglotError) as exc:
        return {"valid": False, "statements": 0, "errors": [{"description": str(exc)}]}
    stmts = [p for p in parsed if p is not None]
    if not stmts:
        return {"valid": False, "statements": 0, "errors": [{"description": "empty query"}]}
    return {"valid": True, "statements": len(stmts), "errors": []}


def _to_sqlite(sql: str, dialect: str) -> list[str]:
    if dialect == "sqlite":
        return [s.sql(dialect="sqlite") for s in sqlglot.parse(sql, read="sqlite") if s]
    return sqlglot.transpile(sql, read=dialect, write="sqlite")


def _normalize(value: Any) -> Any:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, bytes):
        return value.hex()
    return value


def verify_sql(
    query: str,
    setup_sql: str = "",
    expected_rows: list[list[Any]] | None = None,
    dialect: str = "sqlite",
    ordered: bool = False,
    timeout: float = _TIMEOUT,
) -> dict[str, Any]:
    """Check and run a SQL query.

    1. Check the syntax of `query` (and `setup_sql`) for `dialect`.
    2. Run `setup_sql` (CREATE TABLE / INSERT ...) then `query` in an in-memory SQLite DB.
    3. If `expected_rows` is given, compare the result to it (as a multiset unless
       `ordered=True`).

    Returns {ok, valid, columns, rows, row_count, truncated, matches_expected, errors, ...}.
    `ok` is True when the query is valid, runs, and (if given) matches `expected_rows`.
    """
    syntax = check_sql_syntax(query, dialect)
    result: dict[str, Any] = {"ok": False, "valid": syntax["valid"], "dialect": dialect}
    if not syntax["valid"]:
        result["errors"] = syntax["errors"]
        result["stage"] = "syntax"
        return result
    if setup_sql.strip():
        setup_syntax = check_sql_syntax(setup_sql, dialect)
        if not setup_syntax["valid"]:
            return {**result, "stage": "setup_syntax", "errors": setup_syntax["errors"]}

    try:
        setup_stmts = _to_sqlite(setup_sql, dialect) if setup_sql.strip() else []
        query_stmts = _to_sqlite(query, dialect)
    except sqlglot.errors.SqlglotError as exc:
        return {**result, "stage": "transpile", "errors": [{"description": str(exc)}]}
    if dialect != "sqlite":
        result["sqlite_query"] = ";\n".join(query_stmts)

    conn = sqlite3.connect(":memory:")
    deadline = time.monotonic() + timeout
    conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 10_000)
    conn.set_authorizer(_authorizer)
    stage = "setup"
    try:
        for stmt in setup_stmts:
            conn.execute(stmt)
        stage = "query"
        cur = None
        for stmt in query_stmts:
            cur = conn.execute(stmt)
        columns = [d[0] for d in (cur.description or [])] if cur else []
        raw = cur.fetchmany(_MAX_ROWS + 1) if cur and cur.description else []
    except sqlite3.Error as exc:
        msg = str(exc)
        if time.monotonic() > deadline or "interrupted" in msg.lower():
            msg = f"Timed out after {timeout}s"
        return {**result, "stage": stage, "errors": [{"description": msg}]}
    finally:
        conn.close()

    rows = [[_normalize(v) for v in r] for r in raw[:_MAX_ROWS]]
    result.update(
        columns=columns,
        rows=rows,
        row_count=len(rows),
        truncated=len(raw) > _MAX_ROWS,
        errors=[],
    )
    if expected_rows is None:
        result["matches_expected"] = None
        result["ok"] = True
        return result

    expected = [[_normalize(v) for v in r] for r in expected_rows]
    if ordered:
        match = rows == expected
    else:
        match = Counter(map(tuple, rows)) == Counter(map(tuple, expected))
    result["matches_expected"] = match
    result["ok"] = match
    if not match:
        got, want = Counter(map(tuple, rows)), Counter(map(tuple, expected))
        result["missing_rows"] = [list(r) for r in (want - got).elements()][:20]
        result["unexpected_rows"] = [list(r) for r in (got - want).elements()][:20]
        if ordered and not result["missing_rows"] and not result["unexpected_rows"]:
            result["detail"] = "same rows, different order"
    return result
