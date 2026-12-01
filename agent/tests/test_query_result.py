from unittest.mock import patch

import pytest
from core import trino as core_trino
from core.trino import TrinoExecutionResult

from agent.utils.query_result import count_note, count_text, result_table_markdown, result_view


class FakeDB:
    """Trino behind get_trino_connection: a data query over n rows (served in pages like the real cursor) and
    the count query, which answers `count`, or raises `count_error`."""

    def __init__(self, n_rows: int, count: int | None = None, count_error: Exception | None = None,
                 cancel_error: Exception | None = None):
        self.n_rows, self.count, self.count_error, self.cancel_error = n_rows, count, count_error, cancel_error
        self.read = 0
        self.cancelled = False
        self.count_sql = None
        self.count_props = None

    def connect(self, catalog=None, schema=None, session_properties=None):
        db = self

        class Cursor:
            description = [("id",), ("name",)]
            query_id = "q-1"

            def execute(self, sql):
                self.sql = sql
                self.is_count = sql.startswith("SELECT COUNT")
                if self.is_count:
                    db.count_sql, db.count_props = sql, session_properties
                    if db.count_error:
                        raise db.count_error
                self._rows = [[db.count]] if self.is_count else [(i, f"r{i}") for i in range(db.n_rows)]
                self._pos = 0

            def fetchmany(self, size):
                batch = self._rows[self._pos:self._pos + size]
                self._pos += len(batch)
                db.read += 0 if self.is_count else len(batch)
                return batch

            def fetchall(self):
                return self.fetchmany(len(self._rows))

            def cancel(self):
                db.cancelled = True
                if db.cancel_error:
                    raise db.cancel_error

            def close(self):
                pass

        return type("Conn", (), {"cursor": lambda self: Cursor(), "close": lambda self: None})()


COUNT_SQL = "SELECT COUNT(*) FROM (SELECT 1 FROM (SELECT * FROM t) AS q LIMIT 100001) AS c"


def _run(db: FakeDB, keep: int, count_sql: str | None = COUNT_SQL, count_limit: int = 100_000) -> TrinoExecutionResult:
    with patch.object(core_trino.settings, "TRINO_ENABLED", True), \
         patch.object(core_trino, "get_trino_connection", side_effect=db.connect):
        return core_trino.execute_query_counted("SELECT * FROM t", keep, count_sql=count_sql, count_limit=count_limit,
                                                count_timeout_s=15)


def test_a_small_result_is_read_whole_and_not_counted():
    db = FakeDB(100)
    res = _run(db, keep=100)
    assert res.rows == [[i, f"r{i}"] for i in range(100)] and res.columns == ["id", "name"]
    assert (res.total_rows, res.total_rows_exact) == (100, True)
    assert not db.cancelled and db.count_sql is None


def test_a_big_result_reads_one_extra_row_then_trino_counts_it():
    db = FakeDB(6000, count=6000)
    res = _run(db, keep=100)
    assert db.read == 101 and db.cancelled                    # rows beyond keep + 1 are never read
    assert db.count_sql == COUNT_SQL and db.count_props == {"query_max_run_time": "15s"}
    assert res.rows == [[i, f"r{i}"] for i in range(100)]
    assert (res.total_rows, res.total_rows_exact) == (6000, True)


def test_rows_kept_across_pages():
    db = FakeDB(3000, count=3000)
    res = _run(db, keep=1500)
    assert len(res.rows) == 1500 and res.rows[-1] == [1499, "r1499"] and res.total_rows == 3000


def test_a_count_above_the_cap_is_more_than_the_cap():
    res = _run(FakeDB(200_000, count=100_001), keep=100)
    assert (res.total_rows, res.total_rows_exact) == (100_000, False)


def test_a_count_that_fails_or_times_out_is_more_than_the_rows_read():
    timeout = RuntimeError("EXCEEDED_TIME_LIMIT: Query exceeded maximum time limit of 15.00s")
    res = _run(FakeDB(6000, count_error=timeout), keep=100)
    assert res.success and len(res.rows) == 100
    assert (res.total_rows, res.total_rows_exact) == (100, False)


def test_without_a_count_query_a_big_result_is_more_than_the_rows_read():
    db = FakeDB(6000)
    res = _run(db, keep=100, count_sql=None)
    assert db.count_sql is None and (res.total_rows, res.total_rows_exact) == (100, False)


def test_a_failed_cancel_still_returns_the_rows():
    res = _run(FakeDB(6000, count=6000, cancel_error=RuntimeError("cancel failed")), keep=100)
    assert res.success and len(res.rows) == 100 and res.total_rows == 6000


@pytest.mark.parametrize("shown, total, exact, note", [
    (0, 0, True, "0 rows."),
    (1, 1, True, "1 row."),
    (7, 7, True, "All 7 rows are shown."),
    (10, 6000, True, "6,000 rows in total; showing the first 10."),
    (10, 100_000, False, "More than 100,000 rows in total; showing the first 10."),
])
def test_count_note(shown, total, exact, note):
    assert count_note(shown, total, exact) == note


def test_count_text():
    assert count_text(6000) == "6,000" and count_text(100_000, False) == "more than 100,000"


def _result(n_rows: int, total: int, exact: bool = True) -> dict:
    res = TrinoExecutionResult(success=True, rows=[[i, "a|b"] for i in range(n_rows)], columns=["id", "name"],
                               row_count=n_rows, total_rows=total, total_rows_exact=exact, query_id="q")
    return result_view(res)


def test_result_view_keeps_result_max_rows(monkeypatch):
    from agent.utils import query_result
    monkeypatch.setattr(query_result.settings, "RESULT_MAX_ROWS", 100)
    view = _result(150, 6000)
    assert len(view["rows"]) == 100 and view["total_rows"] == 6000 and view["total_rows_exact"]


def test_result_table_says_how_many_rows_are_shown():
    whole = result_table_markdown(_result(2, 2))
    assert whole.splitlines()[:3] == ["| id | name |", "|---|---|", "| 0 | a\\|b |"]
    assert "מוצגות" not in whole
    assert result_table_markdown(_result(3, 6000)).endswith("_מוצגות 3 מתוך 6,000 שורות._")
    assert result_table_markdown(_result(3, 100_000, False)).endswith("_מוצגות 3 מתוך יותר מ-100,000 שורות._")


def test_structured_response_serializes_trino_values():
    import datetime
    import decimal
    import json

    from agent.mcp_server import completed_response

    final = {"columns": ["d", "n"], "rows": [[datetime.date(2026, 11, 29), decimal.Decimal("1.50")]],
             "total_rows": 1, "total_rows_exact": True, "query_id": "q"}
    out = json.loads(completed_response("t", {"summary": "s", "final_result": final}, "SELECT 1", None, False))
    assert out["result"]["rows"] == [["2026-11-29", "1.50"]] and out["result"]["total_rows"] == 1


@pytest.mark.parametrize("value, shown", [
    (13294.269999999999, "13294.27"), (109809273.99993837, "109809273.9999"), (1.0003, "1.0003"), (2.0, "2"),
    (0.1 + 0.2, "0.3"), (0.6930147058823529, "0.693"), (0.000012345, "1.234e-05"), (-3.14159265, "-3.1416"),
    (0.0, "0"), (float("nan"), "nan"),
])
def test_numbers_show_readably(value, shown):
    table = result_table_markdown({"columns": ["v"], "rows": [[value]], "total_rows": 1, "total_rows_exact": True})
    assert table.splitlines()[2] == f"| {shown} |"


@pytest.mark.parametrize("value, shown", [("1.50", "1.50"), ("13490.06", "13490.06"), ("100", "100"),
                                          ("15.533333333333333", "15.5333"), ("0.333333333333", "0.3333")])
def test_decimals_keep_their_scale_unless_it_is_long(value, shown):
    import decimal
    table = result_table_markdown({"columns": ["v"], "rows": [[decimal.Decimal(value)]], "total_rows": 1})
    assert table.splitlines()[2] == f"| {shown} |"


def test_drop_markdown_tables():
    from agent.utils.query_result import drop_markdown_tables

    text = ("## הלקוחות המובילים\n\nהסבר קצר.\n\n### סיכום התוצאות\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n"
            "### מה המשמעות?\n\n- נקודה | עם קו\n\nסוף.")
    assert drop_markdown_tables(text) == ("## הלקוחות המובילים\n\nהסבר קצר.\n\n### מה המשמעות?\n\n- נקודה | עם קו\n\n"
                                          "סוף.")
    assert drop_markdown_tables("| not | a table |\nplain") == "| not | a table |\nplain"  # no separator row
    assert drop_markdown_tables("טקסט\n\n|a|b|\n|:---|---:|\n|1|2|") == "טקסט"


@pytest.mark.asyncio
async def test_structured_run_that_raises_is_a_reply_without_an_answer():
    """The structured graph raised (e.g. the model server answered 500): a normal reply, not a tool error."""
    import json
    from unittest.mock import AsyncMock, patch

    from agent import mcp_server

    with patch.object(mcp_server.agent_graph, "ainvoke", AsyncMock(side_effect=RuntimeError("Error code: 500"))):
        result, failure = await mcp_server._invoke_graph({"user_query": "q"}, {"configurable": {"thread_id": "t"}})
    assert result is None and isinstance(failure, RuntimeError)
    out = json.loads(mcp_server.failed_response("t", failure))
    assert out["status"] == "completed" and out["is_unanswerable"] is False  # a failed run, not an unanswerable question
    assert out["error"] == "שגיאה בהרצת הסוכן (RuntimeError: Error code: 500)"  # callers see why (e.g. retry a 429)
    assert out["summary"] == "⚠️ לא התקבלה תשובה: שגיאה בהרצת הסוכן (RuntimeError: Error code: 500)"
