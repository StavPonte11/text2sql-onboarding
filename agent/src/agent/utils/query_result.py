"""
Query results for both agents: what an LLM sees and what the user gets.

SQL runs exactly as written: no LIMIT is added. Only the first rows are read from Trino (one more than
needed, then the query is cancelled). When more rows exist, Trino counts them without sending them
(count_sql: SELECT count(*) over the query, capped at ROW_COUNT_LIMIT + 1 rows, within ROW_COUNT_TIMEOUT_S);
a capped count is reported as "more than ROW_COUNT_LIMIT", a count that failed or timed out as "more than"
the rows read.

- An LLM sees at most CONTEXT_MAX_ROWS rows, always with the total (context_rows / count_note).
- The user gets up to RESULT_MAX_ROWS rows with the same total (result_view / result_table_markdown).
"""

import math
import re
from decimal import Decimal
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from agent.config import settings
from core.trino import TrinoExecutionResult, execute_query_counted


def count_sql(sql: str, limit: int) -> str | None:
    """SQL that counts the rows `sql` returns, up to limit + 1, without returning them; None when `sql` isn't a
    query (SHOW / DESCRIBE) or can't be parsed."""
    try:
        tree = sqlglot.parse_one(sql, read="trino")
    except SqlglotError:
        return None
    if not isinstance(tree, (exp.Select, exp.SetOperation, exp.Subquery)):
        return None
    capped = exp.select(exp.Literal.number(1)).from_(tree.subquery("q")).limit(limit + 1)
    return exp.select(exp.Count(this=exp.Star())).from_(capped.subquery("c")).sql(dialect="trino")


def run_query(sql: str, keep_rows: int | None = None, reuse_connection: bool = False) -> TrinoExecutionResult:
    """Run `sql` as written; keep its first rows (default: enough for both the LLM and the user) and count all."""
    keep = keep_rows if keep_rows is not None else max(settings.RESULT_MAX_ROWS, settings.CONTEXT_MAX_ROWS)
    return execute_query_counted(sql, keep, count_sql=count_sql(sql, settings.ROW_COUNT_LIMIT),
                                 count_limit=settings.ROW_COUNT_LIMIT, count_timeout_s=settings.ROW_COUNT_TIMEOUT_S,
                                 reuse_connection=reuse_connection)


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


_DECIMALS_SHOWN = 4


def _number(value: float | Decimal) -> str:
    """A number for the table: at most 4 decimal places (trailing zeros dropped), 4 significant digits below 1.
    Display only: the result's data keeps the exact value."""
    if value == 0 or not math.isfinite(value):
        return str(value) if value != 0 else "0"
    text = format(value, f".{_DECIMALS_SHOWN}f" if abs(value) >= 1 else f".{_DECIMALS_SHOWN}g")
    if "." in text and "e" not in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float):
        text = _number(value)  # 13294.269999999999 -> 13294.27, 0.6930147058823529 -> 0.693
    elif isinstance(value, Decimal) and value.as_tuple().exponent < -_DECIMALS_SHOWN:
        text = _number(value)  # a computed decimal such as 15.533333333333333 -> 15.5333
    else:
        text = str(value)  # integers, text, dates, and decimals as stored (1.50)
    return text.replace("|", "\\|").replace("\n", " ")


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


_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
_TABLE_SEPARATOR = re.compile(r"^\s*\|(\s*:?-{3,}:?\s*\|)+\s*$")
_HEADING = re.compile(r"^\s*#{1,6}\s")


def drop_markdown_tables(text: str) -> str:
    """`text` without Markdown tables (and without a heading left with nothing under it).

    The user's result table is built from Trino's rows (result_table_markdown); a table an LLM typed into its
    summary would repeat it, from at most the rows it saw, with values it may have retyped wrongly.
    """
    lines = text.splitlines()
    kept: list[str] = []
    i = 0
    while i < len(lines):
        j = i
        while j < len(lines) and _TABLE_ROW.match(lines[j]):
            j += 1
        if j - i >= 2 and any(_TABLE_SEPARATOR.match(line) for line in lines[i:j]):
            i = j  # a table: drop it
            continue
        kept.extend(lines[i:j] if j > i else [lines[i]])
        i = max(j, i + 1)
    out: list[str] = []
    for n, line in enumerate(kept):
        if _HEADING.match(line):
            rest = next((later for later in kept[n + 1:] if later.strip()), None)
            if rest is None or _HEADING.match(rest):
                continue  # its section was only a table
        out.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()
