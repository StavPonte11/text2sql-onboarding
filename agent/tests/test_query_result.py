from unittest.mock import patch

import pytest
from core import trino as core_trino
from core.trino import TrinoExecutionResult

from agent.utils.query_result import count_note, count_text, result_table_markdown, result_view


class FakeCursor:
    """A Trino DBAPI cursor over n rows, served in pages like the real one."""

    def __init__(self, n_rows: int):
        self._rows = [(i, f"r{i}") for i in range(n_rows)]
        self._pos = 0
        self.fetched = 0
        self.cancelled = False
        self.description = [("id",), ("name",)]
        self.query_id = "q-1"

    def execute(self, sql):
        self.sql = sql

    def fetchmany(self, size):
        batch = self._rows[self._pos:self._pos + size]
        self._pos += len(batch)
        self.fetched += len(batch)
        return batch

    def cancel(self):
        self.cancelled = True

    def close(self):
        pass


def _run(n_rows: int, keep: int, count_limit: int) -> tuple[TrinoExecutionResult, FakeCursor]:
    cursor = FakeCursor(n_rows)
    conn = type("Conn", (), {"cursor": lambda self: cursor, "close": lambda self: None})()
    with patch.object(core_trino.settings, "TRINO_ENABLED", True), \
         patch.object(core_trino, "get_trino_connection", return_value=conn):
        return core_trino.execute_query_counted("SELECT * FROM t", keep, count_limit), cursor


def test_keeps_the_first_rows_and_counts_all():
    res, cursor = _run(6000, keep=100, count_limit=100_000)
    assert res.success and cursor.sql == "SELECT * FROM t"
    assert res.rows == [[i, f"r{i}"] for i in range(100)]
    assert (res.total_rows, res.total_rows_exact) == (6000, True)
    assert res.columns == ["id", "name"] and not cursor.cancelled


def test_counting_stops_and_the_query_is_cancelled_past_the_limit():
    res, cursor = _run(50_000, keep=10, count_limit=2_500)
    assert (res.total_rows, res.total_rows_exact) == (2_500, False)
    assert cursor.cancelled and cursor.fetched < 50_000   # didn't read the whole result
    assert len(res.rows) == 10


def test_a_result_exactly_at_the_limit_is_exact():
    res, cursor = _run(2_500, keep=10, count_limit=2_500)
    assert (res.total_rows, res.total_rows_exact) == (2_500, True) and not cursor.cancelled


def test_count_limit_is_never_below_the_rows_kept():
    res, _ = _run(30, keep=20, count_limit=5)
    assert len(res.rows) == 20 and res.total_rows == 20 and not res.total_rows_exact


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
    assert out["status"] == "completed" and out["is_unanswerable"] is True and "error" not in out
    assert out["summary"] == "⚠️ לא התקבלה תשובה: שגיאה בהרצת הסוכן (RuntimeError: Error code: 500)"
