"""SQL_EXECUTION_BACKEND: trino (default) vs jeen (run_query on the connection), with Jeen mocked."""

import pytest

from agent.utils import sql_executor


class _Res:
    success, rows, columns, error_message = True, [[1]], ["a"], None


@pytest.mark.asyncio
async def test_trino_is_the_default():
    res, total = await sql_executor.execute("SELECT 1", {}, None, trino=lambda sql: _Res())
    assert res.rows == [[1]] and total == 1


@pytest.mark.asyncio
async def test_jeen_rows_and_exact_count_when_truncated(monkeypatch):
    calls = []

    async def fake(sql, cid, max_rows):
        calls.append((sql, cid, max_rows))
        if "count(*)" in sql:
            return {"columns": ["n"], "rows": [{"n": "4321"}], "truncated": False}
        return {"columns": ["b", "a"], "rows": [{"a": "1", "b": "x"}, {"a": "2", "b": None}], "truncated": True}

    monkeypatch.setattr(sql_executor, "_jeen_query", fake)
    res, total = await sql_executor.execute("SELECT b, a FROM t;", {"SQL_EXECUTION_BACKEND": "jeen"}, 7)
    assert res.success and res.columns == ["b", "a"] and res.rows == [["x", "1"], [None, "2"]]
    assert total == 4321 and calls[0] == ("SELECT b, a FROM t;", 7, 1000)
    assert calls[1][0] == "SELECT count(*) AS n FROM (SELECT b, a FROM t) AS _q"


@pytest.mark.asyncio
async def test_jeen_error_and_missing_connection(monkeypatch):
    async def boom(sql, cid, max_rows):
        raise RuntimeError("MCP tool 'run_query' failed: Query failed: relation \"x\" does not exist")

    monkeypatch.setattr(sql_executor, "_jeen_query", boom)
    res, _ = await sql_executor.execute("SELECT * FROM x", {"SQL_EXECUTION_BACKEND": "jeen"}, 1)
    assert not res.success and res.error_message == 'Query failed: relation "x" does not exist'
    res, _ = await sql_executor.execute("SELECT 1", {"SQL_EXECUTION_BACKEND": "jeen"}, None)
    assert not res.success and "connection_id" in res.error_message
