"""Test doubles for agent.utils.query_result's Trino executor (core.trino.execute_query_counted)."""

from core.trino import TrinoExecutionResult


def counted(*results: TrinoExecutionResult | Exception):
    """side_effect for execute_query_counted: each call takes the next *full* result and cuts it like the real
    executor — the first keep_rows rows kept; when more exist, the total from the count query (capped at
    count_limit), or "more than keep_rows" when there is no count query."""
    pending = iter(results)

    def run(sql, keep_rows, count_sql=None, count_limit=None, count_timeout_s=None, reuse_connection=False):
        res = next(pending)
        if isinstance(res, Exception):
            raise res
        if not res.success:
            return res
        n = len(res.rows)
        if n <= keep_rows:
            total, exact = n, True
        elif not count_sql:
            total, exact = keep_rows, False
        elif count_limit is not None and n > count_limit:
            total, exact = count_limit, False
        else:
            total, exact = n, True
        return res.model_copy(update={"rows": res.rows[:keep_rows], "row_count": min(n, keep_rows),
                                      "total_rows": total, "total_rows_exact": exact})

    return run


def rows_result(n_rows: int, columns=("id",), query_id: str | None = "q-1") -> TrinoExecutionResult:
    return TrinoExecutionResult(success=True, rows=[[i] * len(columns) for i in range(n_rows)], columns=list(columns),
                                row_count=n_rows, execution_time_ms=1, query_id=query_id)
