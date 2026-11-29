"""Test doubles for agent.utils.query_result's Trino executor (core.trino.execute_query_counted)."""

from core.trino import TrinoExecutionResult


def counted(*results: TrinoExecutionResult | Exception):
    """side_effect for execute_query_counted: each call takes the next *full* result and cuts it like the real
    executor — the first keep_rows rows kept, all rows counted up to count_limit."""
    pending = iter(results)

    def run(sql, keep_rows, count_limit, reuse_connection=False):
        res = next(pending)
        if isinstance(res, Exception):
            raise res
        if not res.success:
            return res
        n = len(res.rows)
        exact = n <= count_limit
        return res.model_copy(update={"rows": res.rows[:keep_rows], "row_count": min(n, keep_rows),
                                      "total_rows": n if exact else count_limit, "total_rows_exact": exact})

    return run


def rows_result(n_rows: int, columns=("id",), query_id: str | None = "q-1") -> TrinoExecutionResult:
    return TrinoExecutionResult(success=True, rows=[[i] * len(columns) for i in range(n_rows)], columns=list(columns),
                                row_count=n_rows, execution_time_ms=1, query_id=query_id)
