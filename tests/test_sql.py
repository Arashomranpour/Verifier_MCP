"""Tests for the SQL verifier."""

from verifier_mcp import tools

SETUP = """
CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, country TEXT);
INSERT INTO users VALUES (1, 'Ana', 'ES'), (2, 'Bo', 'FR'), (3, 'Cy', 'ES');
"""


def test_syntax_error_is_reported():
    r = tools.verify_sql("SELEC * FROM users", SETUP)
    assert r["ok"] is False and r["valid"] is False and r["errors"]


def test_query_runs_and_matches_expected_unordered():
    r = tools.verify_sql(
        "SELECT country, COUNT(*) FROM users GROUP BY country", SETUP,
        expected_rows=[["FR", 1], ["ES", 2]],
    )
    assert r["ok"] is True and r["matches_expected"] is True
    assert r["columns"] == ["country", "COUNT(*)"]


def test_wrong_result_shows_diff():
    r = tools.verify_sql("SELECT name FROM users WHERE country = 'ES'", SETUP, expected_rows=[["Ana"]])
    assert r["ok"] is False and r["unexpected_rows"] == [["Cy"]]


def test_ordered_comparison():
    r = tools.verify_sql("SELECT id FROM users ORDER BY id DESC", SETUP, expected_rows=[[1], [2], [3]],
                         ordered=True)
    assert r["ok"] is False and r["detail"] == "same rows, different order"


def test_runtime_error_unknown_column():
    r = tools.verify_sql("SELECT age FROM users", SETUP)
    assert r["ok"] is False and r["valid"] is True and r["stage"] == "query"


def test_postgres_dialect_is_transpiled():
    r = tools.verify_sql("SELECT name FROM users WHERE name ILIKE 'a%'", SETUP, dialect="postgres",
                         expected_rows=[["Ana"]])
    assert r["ok"] is True and "sqlite_query" in r


def test_syntax_only_for_other_dialect():
    assert tools.check_sql_syntax("SELECT TOP 5 * FROM t", "tsql")["valid"] is True


def test_attach_and_file_pragmas_are_blocked():
    r = tools.verify_sql("ATTACH DATABASE 'x.db' AS x")
    assert r["ok"] is False
    r = tools.verify_sql("PRAGMA writable_schema = 1")
    assert r["ok"] is False


def test_runaway_query_times_out():
    q = ("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) "
         "SELECT COUNT(*) FROM c")
    r = tools.verify_sql(q, timeout=1.0)
    assert r["ok"] is False and "Timed out" in r["errors"][0]["description"]
