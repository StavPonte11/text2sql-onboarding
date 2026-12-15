"""
SQL tools: run read-only queries on Trino, sample a table, list a column's distinct values, and
dry-run a query (validate_sql).

Every statement goes through agent.utils.sql_guard (one read-only statement, safe identifiers) and runs
as written: no LIMIT is added. How many rows the model sees is decided when they are read
(agent.utils.query_result): at most CONTEXT_MAX_ROWS (distinct values: DISTINCT_VALUES_MAX_ROWS), always
with the total count. Failures carry Trino's own error unchanged (deep_agent.tools.trino_errors). A
successful execute_trino_query is recorded in state, with up to RESULT_MAX_ROWS rows for the user's
answer (deep_agent.answer.verification).
"""

import logging
from typing import Any

from langchain_core.messages import ToolMessage
from langchain_core.tools import tool
from langgraph.types import Command

import deep_agent.tools.trino_errors as trino_errors
from agent.config import settings
from agent.utils import sql_guard
from agent.utils.query_result import count_note, run_query, totals
from agent.utils.sql import clean_sql
from core.trino import TrinoExecutionResult, execute_query_sync
from deep_agent.answer.verification import executed_query_record
from deep_agent.context import Runtime
from deep_agent.observability import annotate_current_span
from deep_agent.tools.envelope import fail, ok

logger = logging.getLogger(__name__)


def _execute(sql: str, keep_rows: int | None = None) -> tuple[str | None, TrinoExecutionResult | None]:
    """Run already-guarded SQL. Returns (failure envelope, None) or (None, result).

    Telemetry (query id, timing, row counts / Trino error) goes onto the current Langfuse tool observation.
    """
    try:
        res = run_query(sql, keep_rows=keep_rows, reuse_connection=True)
    except Exception as e:
        err = trino_errors.from_exception(e)
        annotate_current_span({"error_name": err["name"]}, level="ERROR")
        return fail(err), None
    if not res.success:
        err = trino_errors.from_result(res)
        err["execution_time_ms"] = res.execution_time_ms
        annotate_current_span({
            "trino_query_id": res.query_id,
            "execution_time_ms": res.execution_time_ms,
            "error_name": err["name"],
            "error_type": err.get("type"),
        }, level="ERROR")
        return fail(err), None
    total, exact = totals(res)
    annotate_current_span({
        "trino_query_id": res.query_id,
        "execution_time_ms": res.execution_time_ms,
        "total_rows": total,
        "total_rows_exact": exact,
    })
    return None, res


def _shown(res: TrinoExecutionResult, max_rows: int, noun: tuple[str, str] = ("row", "rows")) -> dict[str, Any]:
    """What the model sees of a result: its first rows, the total, and one line saying both."""
    rows = res.rows[:max_rows]
    total, exact = totals(res)
    return {
        "columns": res.columns,
        "rows": rows,
        "total_rows": total,
        "total_rows_exact": exact,
        "note": count_note(len(rows), total, exact, noun),
        "query_id": res.query_id,
        "execution_time_ms": res.execution_time_ms,
    }


@tool
def execute_trino_query(sql: str, runtime: Runtime = None) -> str | Command:
    """
    Executes a read-only Trino SQL query and returns its first rows and its total row count.

    Use this to test SQL queries against the actual database and perform exploratory data analysis.
    Only a single SELECT / WITH (or SHOW / DESCRIBE) statement is accepted; anything that writes,
    multiple statements, SQL comments and TABLE(...) pass-through functions are rejected with
    error.name FORBIDDEN_STATEMENT.

    The query runs exactly as you wrote it. You see its first rows (up to a configured number) in
    data.rows, and data.total_rows is how many rows it returned in total (data.note says both). Very
    large results are counted only up to a limit (data.total_rows_exact is then false). Don't add a
    LIMIT just to see fewer rows; write LIMIT only when the answer itself needs it (e.g. a top N).

    A successful query's result has data.execution_id: to answer with this run, submit_answer takes
    that id (its SQL and rows are then the answer — you never retype the SQL).

    On failure, error carries Trino's own error, unmodified:
    - error.name: Trino's error code (e.g. SYNTAX_ERROR, COLUMN_NOT_FOUND, TYPE_MISMATCH,
      EXPRESSION_NOT_AGGREGATE, DIVISION_BY_ZERO)
    - error.type: Trino's error class — USER_ERROR means the SQL itself is wrong;
      INSUFFICIENT_RESOURCES, INTERNAL_ERROR and EXTERNAL come from the cluster or the source database
    - error.message: Trino's message; error.location: {line, column} of the offending token
    Two errors don't come from Trino: FORBIDDEN_STATEMENT (rejected before reaching Trino — rewrite
    as a single read-only query) and CONNECTION_ERROR (Trino could not be reached).

    Args:
        sql (str): The exact Trino SQL query string to execute. Markdown fences and trailing
                   semicolons are stripped automatically.
    """
    try:
        guarded = sql_guard.prepare(clean_sql(sql))
    except sql_guard.GuardError as e:
        return fail(trino_errors.forbidden(str(e)))
    failure, res = _execute(guarded.sql)
    if res is None:
        return failure
    shown = _shown(res, settings.CONTEXT_MAX_ROWS)
    if not guarded.is_query or runtime is None or not runtime.tool_call_id:
        return ok(shown)
    # Record the successful execution so the final answer can be bound to it by its id
    # (deep_agent.answer.verification).
    record = executed_query_record(sql, guarded.sql, res)
    content = ok({"execution_id": record["execution_id"], **shown})
    return Command(update={
        "executed_queries": [record],
        "messages": [ToolMessage(content=content, tool_call_id=runtime.tool_call_id, name="execute_trino_query")],
    })


@tool
def get_sample_rows(table_name: str) -> str:
    """
    Retrieves a few raw data rows from a table using a live Trino query.

    Use this only when schema profiles don't provide enough context and you must see exact raw
    data formats (e.g., date formatting, nested JSON structure, exact string casing).
    Do NOT use this for counting or aggregating data (the table's size is not counted).

    Args:
        table_name (str): The fully qualified exact name of the table, e.g. '"catalog"."schema"."table"'.
    """
    rows = settings.CONTEXT_MAX_ROWS
    try:
        sql = sql_guard.sample_rows_sql(table_name, rows)
    except sql_guard.GuardError as e:
        return fail(trino_errors.forbidden(str(e)))
    failure, res = _execute(sql, keep_rows=rows)
    if res is None:
        return failure
    note = (f"A sample of {len(res.rows)} rows from the table." if len(res.rows) >= rows
            else f"The table has {len(res.rows)} rows.")
    return ok({"columns": res.columns, "rows": res.rows, "note": note,
               "query_id": res.query_id, "execution_time_ms": res.execution_time_ms})


@tool
def get_column_distinct_values(table_name: str, column_name: str) -> str:
    """
    Executes a live Trino query to fetch unique values for a specific column.
    Use this to see exact existing strings in the database before writing an exact-match WHERE clause.

    BEST USED FOR:
    - Low-cardinality `categorical` columns (e.g. status, priority, category) where you want to see all
      5-20 possible valid values, and the catalog doesn't already list all of them.

    DO NOT USE FOR:
    - High-cardinality columns (`large_categorical`, `large_unit_id`, names, SKUs, cities). Listing
      arbitrary values from a table with thousands of entities wastes tokens and latency without finding the
      specific entity you need. Use `search_column_values` instead for targeted entity search.
    - Numeric, date, or continuous columns (checking unique values is meaningless for value matching).
    - Columns whose values the catalog already lists in full ("values (all)").

    Returns the first distinct values (up to a configured number) in data.rows, and data.total_rows =
    how many distinct values the column has (data.note says both).

    Args:
        table_name (str): The fully qualified exact name of the table.
        column_name (str): The exact name of the column (plain or double-quoted; spaces and Hebrew are fine).
    """
    try:
        sql = sql_guard.distinct_values_sql(table_name, column_name)
    except sql_guard.GuardError as e:
        return fail(trino_errors.forbidden(str(e)))
    failure, res = _execute(sql, keep_rows=settings.DISTINCT_VALUES_MAX_ROWS)
    if res is None:
        return failure
    return ok(_shown(res, settings.DISTINCT_VALUES_MAX_ROWS, ("distinct value", "distinct values")))


_VALIDATE_PREFIX = "EXPLAIN (TYPE VALIDATE) "


@tool
def validate_sql(sql: str) -> str:
    """
    Asks Trino to check a query without running it (EXPLAIN (TYPE VALIDATE)). Trino parses it and
    resolves it against the catalog: syntax, table and column names, types and function signatures.
    No data is read.

    Optional. For an invalid query, execute_trino_query fails at the same checking step, just as
    fast and without reading data, with the same error fields — so validating first usually
    saves nothing. Use it only to check a draft you do not want to run yet. It cannot tell you
    whether the query returns rows.

    Returns ok=true with data.valid=true, or ok=false with the same error fields as
    execute_trino_query (error.name, error.type, error.message, error.location).

    Args:
        sql (str): The exact Trino SQL query string to validate.
    """
    sql_clean = clean_sql(sql)
    try:
        sql_guard.parse_read_statement(sql_clean)
    except sql_guard.GuardError as e:
        return fail(trino_errors.forbidden(str(e)))
    try:
        res = execute_query_sync(f"{_VALIDATE_PREFIX}{sql_clean}", reuse_connection=True)
    except Exception as e:
        return fail(trino_errors.from_exception(e))
    if res.success:
        return ok({"valid": True})
    err = trino_errors.from_result(res)
    location = err.get("location")
    if location and location["line"] == 1:
        # Trino counts columns from the start of "EXPLAIN (TYPE VALIDATE) ..."; report them against the caller's SQL.
        location["column"] = max(1, location["column"] - len(_VALIDATE_PREFIX))
    return fail(err)
