"""
Query results for both agents: what an LLM sees and what the user gets.

SQL runs exactly as written: no LIMIT is added. Its rows are streamed from Trino; the first ones are kept
and the rest only counted, up to ROW_COUNT_LIMIT (then the query is cancelled and the total is reported
as "more than ROW_COUNT_LIMIT").

- An LLM sees at most CONTEXT_MAX_ROWS rows, always with the total (context_rows / count_note).
- The user gets up to RESULT_MAX_ROWS rows with the same total (result_view / result_table_markdown).
"""

from typing import Any

from agent.config import settings
from core.trino import TrinoExecutionResult, execute_query_counted


def run_query(sql: str, keep_rows: int | None = None, reuse_connection: bool = False) -> TrinoExecutionResult:
    """Run `sql` as written; keep its first rows (default: enough for both the LLM and the user), count all."""
    keep = keep_rows if keep_rows is not None else max(settings.RESULT_MAX_ROWS, settings.CONTEXT_MAX_ROWS)
    return execute_query_counted(sql, keep, settings.ROW_COUNT_LIMIT, reuse_connection=reuse_connection)


def count_text(total: int, exact: bool = True) -> str:
    return f"{total:,}" if exact else f"more than {total:,}"


def count_note(shown: int, total: int, exact: bool = True, noun: tuple[str, str] = ("row", "rows")) -> str:
    """One line for an LLM: how many rows (or values) there are and how many of them it sees."""
    one, many = noun
    if exact and total == 0:
        return f"0 {many}."
    if exact and shown >= total:
        return f"1 {one}." if total == 1 else f"All {total:,} {many} are shown."
    return f"{count_text(total, exact).capitalize()} {many} in total; showing the first {shown:,}."


def totals(res: TrinoExecutionResult) -> tuple[int, bool]:
    """(total rows, exact?) of a result; one without a count (not from run_query) is its own rows."""
    return (res.total_rows, res.total_rows_exact) if res.total_rows is not None else (res.row_count, True)


def context_rows(rows: list[list[Any]]) -> list[list[Any]]:
    return rows[: settings.CONTEXT_MAX_ROWS]


def result_view(res: TrinoExecutionResult) -> dict[str, Any]:
    """The final result for the user: up to RESULT_MAX_ROWS rows and the query's total row count."""
    total, exact = totals(res)
    return {
        "columns": res.columns,
        "rows": res.rows[: settings.RESULT_MAX_ROWS],
        "total_rows": total,
        "total_rows_exact": exact,
        "query_id": res.query_id,
    }


def _cell(value: Any) -> str:
    return "" if value is None else str(value).replace("|", "\\|").replace("\n", " ")


def result_table_markdown(result: dict[str, Any]) -> str:
    """The user's result as a Markdown table, with "showing N of M rows" (Hebrew) when it was cut."""
    columns, rows = result["columns"], result["rows"]
    header = "| " + " | ".join(_cell(c) for c in columns) + " |"
    sep = "|" + "---|" * len(columns)
    body = ["| " + " | ".join(_cell(v) for v in row) + " |" for row in rows]
    table = "\n".join([header, sep, *body])
    total, exact = result["total_rows"], result.get("total_rows_exact", True)
    if exact and len(rows) >= total:
        return table
    of = f"{total:,}" if exact else f"יותר מ-{total:,}"
    return table + f"\n\n_מוצגות {len(rows):,} מתוך {of} שורות._"
