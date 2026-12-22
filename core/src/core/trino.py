"""
trino.py — Real Trino connection and execution helper.
"""

import logging
import threading
import time
from typing import Any, Callable

import trino
import trino.exceptions
from pydantic import BaseModel
import urllib3
from core.config import settings
from core.connection_guard import get_connection_guard, guarded

if not settings.TRINO_VERIFY:
    # Suppress unverified HTTPS warnings for dev internal endpoints
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logger = logging.getLogger(__name__)

# Per-thread reusable connections for callers that opt in (execute_query_sync(reuse_connection=True)).
_thread_local = threading.local()


def _reusable_connection():
    conn = getattr(_thread_local, "connection", None)
    if conn is None or getattr(_thread_local, "guard", None) is not get_connection_guard():
        conn = get_trino_connection()
        _thread_local.connection = conn
        _thread_local.guard = get_connection_guard()
    return conn


def _drop_reusable_connection() -> None:
    conn = getattr(_thread_local, "connection", None)
    _thread_local.connection = None
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


class TrinoExecutionResult(BaseModel):
    success: bool
    rows: list[list[Any]] = []
    columns: list[str] = []
    row_count: int = 0
    execution_time_ms: int = 0
    error_message: str | None = None     # str(exception) — the full text callers have always received
    # Structured Trino error details (populated from trino.exceptions.TrinoQueryError)
    trino_message: str | None = None     # Trino's own message, e.g. "line 1:15: Table 't' does not exist"
    error_name: str | None = None        # e.g. SYNTAX_ERROR, COLUMN_NOT_FOUND, FUNCTION_NOT_FOUND
    error_type: str | None = None        # USER_ERROR | INSUFFICIENT_RESOURCES | INTERNAL_ERROR | EXTERNAL
    error_code: int | None = None
    error_location: tuple[int, int] | None = None  # (line, column) of the offending token
    query_id: str | None = None
    # Rows the query produced; with execute_query_counted, `rows` holds only the first of them. When the
    # exact total is unknown (count capped, timed out or not possible), total_rows is a lower bound and
    # total_rows_exact is False: "more than total_rows".
    total_rows: int | None = None
    total_rows_exact: bool = True


def get_trino_connection(
    catalog: str | None = None, schema: str | None = None, session_properties: dict[str, str] | None = None
):
    """Create a real Trino DBAPI connection from settings.

    Args:
        catalog: Override the default catalog (settings.TRINO_CATALOG).
                 Pass a table's specific catalog to run queries in the right context.
        schema:  Override the default schema (settings.TRINO_SCHEMA).
        session_properties: Trino session properties for this connection (e.g. query_max_run_time).
    """
    auth = None
    if settings.TRINO_CERT_PATH and settings.TRINO_KEY_PATH:
        auth = trino.auth.CertificateAuthentication(
            settings.TRINO_CERT_PATH, settings.TRINO_KEY_PATH
        )
    elif settings.TRINO_PASSWORD:
        auth = trino.auth.BasicAuthentication(
            settings.TRINO_USER, settings.TRINO_PASSWORD
        )

    return guarded(trino.dbapi.connect(
        host=settings.TRINO_HOST,
        port=settings.TRINO_PORT,
        user=settings.TRINO_USER,
        catalog=catalog or settings.TRINO_CATALOG,
        schema=schema or settings.TRINO_SCHEMA,
        http_scheme=settings.TRINO_HTTP_SCHEME,
        auth=auth,
        request_timeout=settings.TRINO_REQUEST_TIMEOUT,
        timezone=settings.TRINO_TIMEZONE,
        verify=settings.TRINO_VERIFY,
        **({"session_properties": session_properties} if session_properties else {}),
    ))


FetchStrategy = Callable[[Any], tuple[list, int, bool]]  # cursor -> (rows, total rows, total exact?)


def _fetch_all(cur: Any) -> tuple[list, int, bool]:
    rows = cur.fetchall()
    return rows, len(rows), True


def _fetch_first(keep_rows: int) -> FetchStrategy:
    """Read keep_rows + 1 rows at most; when the extra row arrives, cancel the query (more rows exist)."""

    def fetch(cur: Any) -> tuple[list, int, bool]:
        rows = cur.fetchmany(keep_rows + 1)
        if len(rows) <= keep_rows:
            return rows, len(rows), True
        try:
            cur.cancel()  # the rest isn't read: Trino stops the query, as a LIMIT would
        except Exception as exc:
            logger.warning(f"[CoreTrinoClient] cancel after {keep_rows} rows failed: {exc}")
        return rows[:keep_rows], keep_rows, False  # "more than keep_rows" until counted

    return fetch


def execute_query_counted(
    sql: str,
    keep_rows: int,
    count_sql: str | None = None,
    count_limit: int | None = None,
    count_timeout_s: float | None = None,
    reuse_connection: bool = False,
) -> TrinoExecutionResult:
    """Execute `sql` exactly as written; return its first `keep_rows` rows and how many rows it produced.

    Only keep_rows + 1 rows are read; when more exist the query is cancelled, and `count_sql` (the query's
    row count, computed by Trino without moving rows; built by the caller, e.g. capped at count_limit + 1) runs
    with Trino's query_max_run_time = count_timeout_s. A count above count_limit reports count_limit, inexact;
    no count_sql, a failed or timed-out count reports keep_rows, inexact ("more than keep_rows").
    """
    res = _execute(sql, _fetch_first(keep_rows), reuse_connection=reuse_connection)
    if not res.success or res.total_rows_exact or not count_sql:
        return res
    props = {"query_max_run_time": f"{int(count_timeout_s)}s"} if count_timeout_s else None
    counted = _execute(count_sql, _fetch_all, session_properties=props)
    if not (counted.success and counted.rows and isinstance(counted.rows[0][0], int)):
        logger.warning(f"[CoreTrinoClient] row count unavailable ({counted.error_name or counted.error_message}): "
                       f"reporting more than {keep_rows}")
        return res
    total = counted.rows[0][0]
    if count_limit is not None and total > count_limit:
        return res.model_copy(update={"total_rows": count_limit, "total_rows_exact": False})
    return res.model_copy(update={"total_rows": max(total, keep_rows + 1), "total_rows_exact": True})


def execute_query_sync(
    sql: str,
    table_id: str = "",
    params: tuple | dict | list | None = None,
    reuse_connection: bool = False,
    catalog: str | None = None,
    schema: str | None = None,
) -> TrinoExecutionResult:
    """
    Execute a SQL query against the real Trino cluster.

    reuse_connection=True keeps one DBAPI connection per thread (no new HTTP/TLS setup per
    query); a failed query drops it so the next call reconnects. The kept connection uses the
    default catalog/schema, so a catalog or schema override always gets its own connection.
    """
    return _execute(sql, _fetch_all, table_id, params, reuse_connection, catalog, schema)


def _execute(
    sql: str,
    fetch: FetchStrategy,
    table_id: str = "",
    params: tuple | dict | list | None = None,
    reuse_connection: bool = False,
    catalog: str | None = None,
    schema: str | None = None,
    session_properties: dict[str, str] | None = None,
) -> TrinoExecutionResult:
    reuse_connection = reuse_connection and catalog is None and schema is None and not session_properties
    start_time = time.time()
    log_sql = sql.strip().replace("\n", " ")[:300]
    logger.info(f"[CoreTrinoClient] table_id={table_id} | {log_sql}")

    if not settings.TRINO_ENABLED:
        logger.warning("[CoreTrinoClient] TRINO_ENABLED=False — skipping real query")
        return TrinoExecutionResult(
            success=False,
            error_message="Trino disabled (TRINO_ENABLED=False)",
            execution_time_ms=0,
        )

    conn = None
    cur = None
    try:
        conn = (_reusable_connection() if reuse_connection
                else get_trino_connection(catalog=catalog, schema=schema, session_properties=session_properties))
        cur = conn.cursor()
        if params is not None:
            cur.execute(sql, params)
        else:
            cur.execute(sql)
        rows, total, exact = fetch(cur)
        columns = [desc[0] for desc in cur.description] if cur.description else []
        query_id = getattr(cur, "query_id", None)
        execution_time_ms = int((time.time() - start_time) * 1000)
        logger.info(f"[CoreTrinoClient] OK — {total}{'' if exact else '+'} rows in {execution_time_ms}ms")
        cur.close()
        if not reuse_connection:
            conn.close()
        return TrinoExecutionResult(
            success=True,
            rows=[list(r) for r in rows],
            columns=columns,
            row_count=len(rows),
            execution_time_ms=execution_time_ms,
            query_id=query_id,
            total_rows=total,
            total_rows_exact=exact,
        )
    except Exception as exc:
        execution_time_ms = int((time.time() - start_time) * 1000)
        logger.error(f"[CoreTrinoClient] FAILED in {execution_time_ms}ms: {exc}")
        if cur is not None:
            try:
                cur.close()
            except:
                pass
        if reuse_connection:
            _drop_reusable_connection()
        elif conn is not None:
            try:
                conn.close()
            except:
                pass
        details: dict[str, Any] = {}
        if isinstance(exc, trino.exceptions.TrinoQueryError):
            details = {
                "trino_message": exc.message,
                "error_name": exc.error_name,
                "error_type": exc.error_type,
                "error_code": exc.error_code,
                "error_location": exc.error_location,
                "query_id": exc.query_id,
            }
        return TrinoExecutionResult(
            success=False,
            rows=[],
            columns=[],
            row_count=0,
            execution_time_ms=execution_time_ms,
            error_message=str(exc),
            **details,
        )
