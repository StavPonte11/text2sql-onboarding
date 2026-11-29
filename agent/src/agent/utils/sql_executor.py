"""
Where the refiner runs its SQL — SQL_EXECUTION_BACKEND (runtime flag or env), default "trino".

- "trino": core.trino.execute_query_sync, as before (the configured Trino catalog, whatever the connection).
- "jeen":  the Jeen MCP `run_query` tool on the request's connection_id — for connections Trino can't reach
           (e.g. the Postgres `bird` benchmark connection). Jeen returns at most JEEN_MAX_ROWS rows (its own
           limit is 1000) with every value as text; when it reports truncation, one extra
           `SELECT count(*) FROM (<sql>)` gets the exact row count, so the refiner's Row Count stays true.

Both return a core.trino.TrinoExecutionResult; `total_rows` (exact count, may exceed len(rows)) is returned alongside.
"""

import asyncio
import logging
import time

from agent.config import settings
from core.trino import TrinoExecutionResult, execute_query_sync

logger = logging.getLogger(__name__)

JEEN_MAX_ROWS = 1000  # the Jeen run_query tool rejects max_rows above 1000


def backend(runtime_flags: dict | None) -> str:
    return str((runtime_flags or {}).get("SQL_EXECUTION_BACKEND", settings.SQL_EXECUTION_BACKEND)).lower()


async def _jeen_query(sql: str, connection_id: int, max_rows: int) -> dict:
    from agent.utils.jeen_metadata_client import get_jeen_metadata_client

    return await get_jeen_metadata_client().run_query(sql, max_rows=max_rows, connection_id=connection_id)


async def _jeen_execute(sql: str, connection_id: int) -> tuple[TrinoExecutionResult, int]:
    started = time.time()
    try:
        res = await _jeen_query(sql, connection_id, JEEN_MAX_ROWS)
    except Exception as e:  # JeenMetadataError carries the database's error text
        msg = str(e).split("failed: ", 1)[-1]
        return TrinoExecutionResult(success=False, error_message=msg,
                                    execution_time_ms=int((time.time() - started) * 1000)), 0
    columns = list(res.get("columns") or [])
    rows = [[r.get(c) for c in columns] for r in res.get("rows") or []]
    total = len(rows)
    if res.get("truncated"):
        try:
            count = await _jeen_query(f"SELECT count(*) AS n FROM ({sql.rstrip().rstrip(';')}) AS _q", connection_id, 1)
            total = int(count["rows"][0]["n"])
        except Exception as e:
            logger.warning(f"[sql_executor] exact row count failed, reporting {total}+: {e}")
    return TrinoExecutionResult(success=True, rows=rows, columns=columns, query_id=res.get("trace_id"),
                                execution_time_ms=int((time.time() - started) * 1000)), total


async def execute(sql: str, runtime_flags: dict | None, connection_id: int | None,
                  trino=execute_query_sync) -> tuple[TrinoExecutionResult, int]:
    """Run `sql` on the configured backend. Returns (result, total_rows). `trino` is the Trino call (patchable by callers)."""
    if backend(runtime_flags) == "jeen":
        if connection_id is None:
            return TrinoExecutionResult(success=False, error_message="SQL_EXECUTION_BACKEND=jeen needs a connection_id"), 0
        return await _jeen_execute(sql, connection_id)
    res = await asyncio.to_thread(trino, sql)
    return res, len(res.rows or [])
