import json
from unittest.mock import patch

import pytest
from core.trino import TrinoExecutionResult

from agent.utils import query_result
from deep_agent import tools
from deep_agent.tools import sql as sql_tools
from tests.trino_fakes import counted, rows_result


@pytest.fixture
def trino():
    """execute_query_counted (behind every row-returning tool), cutting full results like the real one."""
    with patch.object(query_result, "execute_query_counted") as mock:
        yield mock


@pytest.fixture
def limits(monkeypatch):
    s = query_result.settings
    monkeypatch.setattr(s, "CONTEXT_MAX_ROWS", 10)
    monkeypatch.setattr(s, "RESULT_MAX_ROWS", 100)
    monkeypatch.setattr(s, "DISTINCT_VALUES_MAX_ROWS", 50)
    monkeypatch.setattr(s, "ROW_COUNT_LIMIT", 100_000)
    monkeypatch.setattr(s, "ROW_COUNT_TIMEOUT_S", 15.0)
    return s


def _run(trino, *results, **args):
    trino.side_effect = counted(*results)
    return json.loads(tools.execute_trino_query.invoke(args))


@pytest.mark.parametrize("sql", ["DROP TABLE t", "DELETE FROM t", "SELECT 1; DROP TABLE t", "SELECT 1 -- x\n; DROP TABLE t"])
def test_forbidden_sql_never_reaches_trino(trino, sql):
    out = json.loads(tools.execute_trino_query.invoke({"sql": sql}))
    assert out["ok"] is False
    assert out["error"]["name"] == "FORBIDDEN_STATEMENT"
    trino.assert_not_called()


def test_sql_runs_as_written_and_the_model_sees_the_first_rows_and_the_total(trino, limits):
    out = _run(trino, rows_result(6000), sql="```sql\nSELECT id FROM t;\n```")
    (sql, keep), kw = trino.call_args.args[:2], trino.call_args.kwargs
    assert sql == "SELECT id FROM t"                     # no LIMIT added
    assert keep == 100                                   # the user's answer; only keep + 1 rows are read
    assert kw["count_sql"] == "SELECT COUNT(*) FROM (SELECT 1 FROM (SELECT id FROM t) AS q LIMIT 100001) AS c"
    assert (kw["count_limit"], kw["count_timeout_s"]) == (100_000, 15.0)  # Trino counts, capped and time-bound
    data = out["data"]
    assert data["rows"] == [[i] for i in range(10)]      # the model sees CONTEXT_MAX_ROWS rows
    assert (data["total_rows"], data["total_rows_exact"]) == (6000, True)
    assert data["note"] == "6,000 rows in total; showing the first 10."


@pytest.mark.parametrize("n, note", [(0, "0 rows."), (1, "1 row."), (3, "All 3 rows are shown."),
                                     (10, "All 10 rows are shown.")])
def test_small_results_are_shown_whole(trino, limits, n, note):
    data = _run(trino, rows_result(n), sql="SELECT id FROM t")["data"]
    assert len(data["rows"]) == n and data["total_rows"] == n and data["note"] == note


def test_a_count_that_is_not_possible_reports_more_than_the_rows_read(trino, limits):
    """SHOW / DESCRIBE have no count query: a long result is "more than" the rows read."""
    data = _run(trino, rows_result(150), sql="SHOW TABLES FROM postgres.public")["data"]
    assert trino.call_args.kwargs["count_sql"] is None
    assert (data["total_rows"], data["total_rows_exact"]) == (100, False)
    assert data["note"] == "More than 100 rows in total; showing the first 10."


def test_counting_stops_at_the_limit(trino, limits, monkeypatch):
    monkeypatch.setattr(limits, "ROW_COUNT_LIMIT", 500)
    data = _run(trino, rows_result(501), sql="SELECT id FROM t")["data"]
    assert (data["total_rows"], data["total_rows_exact"]) == (500, False)
    assert data["note"] == "More than 500 rows in total; showing the first 10."


def test_the_models_own_limit_is_kept(trino, limits):
    _run(trino, rows_result(3), sql="SELECT id FROM t ORDER BY id DESC LIMIT 3")
    assert trino.call_args.args[0] == "SELECT id FROM t ORDER BY id DESC LIMIT 3"


def test_tools_take_no_row_count_argument():
    """The ceiling is ours (CONTEXT_MAX_ROWS / DISTINCT_VALUES_MAX_ROWS); the model can't ask for more or fewer rows."""
    assert set(tools.execute_trino_query.args) == {"sql"}
    assert set(tools.get_sample_rows.args) == {"table_name"}
    assert set(tools.get_column_distinct_values.args) == {"table_name", "column_name"}


def test_limit_defaults(monkeypatch):
    from agent.config import AgentSettings

    for name in ("CONTEXT_MAX_ROWS", "RESULT_MAX_ROWS", "DISTINCT_VALUES_MAX_ROWS", "ROW_COUNT_LIMIT", "ROW_COUNT_TIMEOUT_S"):
        monkeypatch.delenv(name, raising=False)
    s = AgentSettings(_env_file=None)
    assert (s.CONTEXT_MAX_ROWS, s.RESULT_MAX_ROWS, s.DISTINCT_VALUES_MAX_ROWS, s.ROW_COUNT_LIMIT,
            s.ROW_COUNT_TIMEOUT_S) == (10, 100, 50, 100_000, 15.0)


def test_trino_error_is_reported(trino):
    trino.return_value = TrinoExecutionResult(
        success=False, error_message="line 1:8: Column 'x' cannot be resolved",
        error_name="COLUMN_NOT_FOUND", error_type="USER_ERROR",
    )
    out = json.loads(tools.execute_trino_query.invoke({"sql": "SELECT x FROM t"}))
    assert out["error"]["name"] == "COLUMN_NOT_FOUND"


def test_sample_rows_reads_context_max_rows_of_a_hebrew_quoted_table(trino, limits):
    trino.side_effect = counted(rows_result(10))
    out = json.loads(tools.get_sample_rows.invoke({"table_name": '"postgres"."public"."טבלת ערים"'}))
    assert trino.call_args.args[0] == 'SELECT * FROM "postgres"."public"."טבלת ערים" LIMIT 10'
    assert len(out["data"]["rows"]) == 10 and out["data"]["note"] == "A sample of 10 rows from the table."
    assert "total_rows" not in out["data"]               # the table isn't counted


def test_sample_rows_of_a_small_table(trino, limits):
    trino.side_effect = counted(rows_result(3))
    out = json.loads(tools.get_sample_rows.invoke({"table_name": "t"}))
    assert out["data"]["note"] == "The table has 3 rows."


def test_sample_rows_rejects_injection(trino):
    out = json.loads(tools.get_sample_rows.invoke({"table_name": "t; DROP TABLE t"}))
    assert out["error"]["name"] == "FORBIDDEN_STATEMENT"
    trino.assert_not_called()


def test_distinct_values_quotes_hebrew_column_and_counts_every_value(trino, limits):
    trino.side_effect = counted(rows_result(300, columns=["שם עיר"]))
    out = json.loads(tools.get_column_distinct_values.invoke({"table_name": "postgres.public.t", "column_name": "שם עיר"}))
    assert trino.call_args.args[0] == 'SELECT DISTINCT "שם עיר" FROM postgres.public.t'
    assert trino.call_args.args[1] == 50
    data = out["data"]
    assert len(data["rows"]) == 50 and data["total_rows"] == 300
    assert data["note"] == "300 distinct values in total; showing the first 50."


def test_validate_rejects_writes_without_calling_trino(trino):
    with patch.object(sql_tools, "execute_query_sync") as sync:
        out = json.loads(tools.validate_sql.invoke({"sql": "DELETE FROM t"}))
    assert out["ok"] is False
    assert out["error"]["name"] == "FORBIDDEN_STATEMENT"
    sync.assert_not_called()


def test_validate_runs_explain_for_reads():
    with patch.object(sql_tools, "execute_query_sync", return_value=rows_result(0)) as sync:
        assert json.loads(tools.validate_sql.invoke({"sql": "SELECT 1"}))["data"] == {"valid": True}
    assert sync.call_args.args[0] == "EXPLAIN (TYPE VALIDATE) SELECT 1"
