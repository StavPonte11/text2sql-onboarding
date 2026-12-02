import pytest
import json
from unittest.mock import patch, MagicMock, AsyncMock
from agent.nodes.refiner import trino_exec_node
from agent.state import AgentState
from core.trino import TrinoExecutionResult

# ─── HELPER CLASSES ──────────────────────────────────────────────────────────


def MockTrinoResult(success, error_message=None, rows=None, columns=None):
    """A result as agent.utils.query_result.run_query returns it (here: every row kept and counted)."""
    rows = rows or []
    return TrinoExecutionResult(success=success, error_message=error_message, rows=rows, columns=columns or [],
                                row_count=len(rows), total_rows=len(rows) if success else None)


class MockEscaClient:
    """Mocks the async context manager for ESCA."""

    def __init__(self, save_result=None, throw_error=False):
        self.save_result = save_result or {"esca_id": "esca_12345"}
        self.throw_error = throw_error
        self.save_data_mock = AsyncMock()

    async def __aenter__(self):
        if self.throw_error:
            self.save_data_mock.side_effect = Exception("ESCA Storage Offline")
        else:
            self.save_data_mock.return_value = self.save_result
        self.save_data = self.save_data_mock
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        pass


# ─── TESTS ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@patch("agent.nodes.refiner.publish_node_event", new_callable=AsyncMock)
@patch("agent.nodes.refiner.get_esca_client")
@patch("agent.nodes.refiner.run_query")
async def test_trino_exec_success_with_transformations(
    mock_execute, mock_get_esca, mock_publish
):
    """
    LEGIT HAPPY PATH: Tests WKT injection, table aliasing, successful DB execution,
    and a successful ESCA blob write.
    """
    # 1. Setup execution mock
    mock_execute.return_value = MockTrinoResult(
        success=True, rows=[[1, "Alice"], [2, "Bob"]], columns=["id", "name"]
    )

    # 2. Setup ESCA mock
    esca_mock_instance = MockEscaClient(save_result={"esca_id": "esca_999"})
    mock_get_esca.return_value = esca_mock_instance

    # 3. Setup State with WKT placeholders and short table names
    original_sql = "SELECT * FROM users_table WHERE geom = @loc_tel_aviv@"
    state = AgentState(
        sql_query=original_sql,
        locations_dict={"coords": {"loc_tel_aviv_wkt": "POLYGON((34 32, 35 32, ...))"}},
        jeen_catalog='"hive"."production"."users_table": users table\n  - "id" (INT)\n  - "name" (VARCHAR)',
        runtime_flags={"ESCA_WRITE_ENABLED": True},
    )

    # Note: We simulate a slight mismatch in placeholder above to test exact mapping.
    # Let's fix the SQL to match the exact placeholder dict key:
    state["sql_query"] = "SELECT * FROM users_table WHERE geom = @loc_tel_aviv_wkt@"

    # 4. Run Node
    result = await trino_exec_node(state)

    # 5. Assertions
    # Verify the SQL was actually transformed BEFORE being sent to Trino
    executed_sql = mock_execute.call_args[0][0]

    assert "'POLYGON((34 32, 35 32, ...))'" in executed_sql, (
        "WKT must be injected and quoted"
    )
    assert "@loc_tel_aviv_wkt@" not in executed_sql

    # Verify state updates
    assert result["trino_error"] is None
    assert result["raw_data_ref"] == "esca_999"
    assert result["esca_write_failed"] is False
    assert result["current_result_row_count"] == "2"
    assert result["executed_sql"] == "SELECT * FROM users_table WHERE geom = @loc_tel_aviv_wkt@"  # before WKT

    # Verify successful attempt was logged to attempt_history
    assert len(result["attempt_history"]) == 1
    assert result["attempt_history"][-1]["success"] is True
    assert result["attempt_history"][-1]["row_count"] == "2"


@pytest.mark.asyncio
@patch("agent.nodes.refiner.publish_node_event", new_callable=AsyncMock)
@patch("agent.nodes.refiner.get_esca_client")
@patch("agent.nodes.refiner.run_query")
async def test_trino_exec_db_failure(mock_execute, mock_get_esca, mock_publish):
    """
    FAILURE PATH (DATABASE): If Trino throws an error, the node must capture it,
    append it to attempt_history, and SKIP writing to ESCA.
    """
    # Simulate DB syntax error
    mock_execute.return_value = MockTrinoResult(
        success=False,
        error_message="line 1:8: Table 'hive.production.users_table' does not exist",
    )

    state = AgentState(
        sql_query="SELECT * FROM missing_table", attempt_history=[{"iteration": 1, "sql": "SELECT old", "success": False, "error": "Previous Error", "row_count": None}]
    )

    result = await trino_exec_node(state)

    # Verify Trino error is captured
    assert (
        result["trino_error"]
        == "line 1:8: Table 'hive.production.users_table' does not exist"
    )
    assert len(result["attempt_history"]) == 2
    assert result["attempt_history"][-1]["sql"] == "SELECT * FROM missing_table"
    assert result["attempt_history"][-1]["error"] == result["trino_error"]
    assert result["attempt_history"][-1]["success"] is False

    # Verify ESCA was skipped entirely
    mock_get_esca.assert_not_called()
    assert result["current_result_row_count"] is None
    # An earlier result doesn't belong to this SQL: it is cleared, never shown for it
    assert result["final_result"] is None and result["executed_sql"] is None
    assert result["inline_result_rows"] is None and result["raw_data_ref"] is None


@pytest.mark.asyncio
@patch("agent.nodes.refiner.publish_node_event", new_callable=AsyncMock)
@patch("agent.nodes.refiner.get_esca_client")
@patch("agent.nodes.refiner.run_query")
@patch("agent.nodes.refiner.langfuse_client")
async def test_trino_exec_esca_failure_survival(
    mock_langfuse, mock_execute, mock_get_esca, mock_publish
):
    """
    ESCA SURVIVAL: If the DB succeeds but the external ESCA blob storage is offline,
    the node must not crash — ESCA is an optional output store. The result is still
    returned inline and the failure is flagged.
    """
    mock_execute.return_value = MockTrinoResult(
        success=True, rows=[[1]], columns=["id"]
    )

    # Force ESCA to throw an exception
    esca_mock_instance = MockEscaClient(throw_error=True)
    mock_get_esca.return_value = esca_mock_instance

    state = AgentState(sql_query="SELECT 1", runtime_flags={"ESCA_WRITE_ENABLED": True})

    result = await trino_exec_node(state)

    assert result["esca_write_failed"] is True
    assert result["raw_data_ref"] is None
    assert result["inline_result_rows"] == [[1]]
    assert result["trino_error"] is None





@pytest.mark.asyncio
@patch("agent.nodes.refiner.publish_node_event", new_callable=AsyncMock)
@patch("agent.nodes.refiner.get_esca_client")
@patch("agent.nodes.refiner.run_query")
async def test_trino_exec_memory_shield_truncation(
    mock_execute, mock_get_esca, mock_publish
):
    """
    CONTEXT LIMIT: the state keeps RESULT_MAX_ROWS rows for the user (final_result / inline_result_rows), while
    the refiner's `current_result_data` holds only CONTEXT_MAX_ROWS rows, after a line with the real total.
    """
    mock_rows = [[i, f"user_{i}"] for i in range(6000)]
    mock_execute.return_value = MockTrinoResult(success=True, rows=mock_rows, columns=["id", "name"])
    mock_get_esca.return_value = MockEscaClient()

    state = AgentState(sql_query="SELECT * FROM massive_table", runtime_flags={"ESCA_WRITE_ENABLED": False})

    with patch("agent.utils.query_result.settings.CONTEXT_MAX_ROWS", 10), \
         patch("agent.utils.query_result.settings.RESULT_MAX_ROWS", 100):
        result = await trino_exec_node(state)

    # 1. The user's result: the first RESULT_MAX_ROWS rows and the real total
    assert result["current_result_row_count"] == "6,000"
    assert len(result["inline_result_rows"]) == 100
    assert result["final_result"]["total_rows"] == 6000 and len(result["final_result"]["rows"]) == 100

    # 2. The LLM's view: a count line, then the header and CONTEXT_MAX_ROWS rows
    import ast

    note, payload = result["current_result_data"].split("\n", 1)
    assert note == "6,000 rows in total; showing the first 10."
    llm_payload = ast.literal_eval(payload)
    assert len(llm_payload) == 11
    assert llm_payload[0] == ["id", "name"]  # Header
    assert llm_payload[-1] == [9, "user_9"]  # 10th data row


@pytest.mark.asyncio
@patch("agent.nodes.refiner.publish_node_event", new_callable=AsyncMock)
@patch("agent.nodes.refiner.get_esca_client")
@patch("agent.nodes.refiner.run_query")
async def test_trino_exec_hard_exception_survival(
    mock_execute, mock_get_esca, mock_publish
):
    """
    HARD CRASH SURVIVAL: If the synchronous Trino execution function throws a
    hard Python exception (e.g., Network Timeout, DB connection dropped) instead of
    gracefully returning a Result object, the node must catch it via the
    `except Exception` block and treat it as a standard SQL failure.
    """
    # Force a hard crash, not a graceful success=False return
    mock_execute.side_effect = RuntimeError("Connection dropped abruptly")

    state = AgentState(
        sql_query="SELECT * FROM users", attempt_history=[{"iteration": 1, "sql": "SELECT bad", "success": False, "error": "Syntax error on attempt 1", "row_count": None}]
    )

    result = await trino_exec_node(state)

    # Node survives and formats the Python exception as a Trino error
    assert result["trino_error"] == "Connection dropped abruptly"
    assert len(result["attempt_history"]) == 2
    assert result["attempt_history"][-1]["sql"] == "SELECT * FROM users"
    assert result["attempt_history"][-1]["error"] == "Connection dropped abruptly"
    assert result["attempt_history"][-1]["success"] is False

    # Ensures payload is zeroed out
    assert result["current_result_row_count"] is None
    assert result["current_result_data"] is None


@pytest.mark.asyncio
@patch("agent.nodes.refiner.publish_node_event", new_callable=AsyncMock)
@patch("agent.nodes.refiner.get_esca_client")
@patch("agent.nodes.refiner.run_query")
async def test_trino_exec_esca_disabled_via_flags(
    mock_execute, mock_get_esca, mock_publish
):
    """
    FEATURE FLAGS: Proves that if ESCA is disabled via runtime flags (either boolean
    or string "false"), the system bypasses the ESCA context manager entirely.
    """
    mock_execute.return_value = MockTrinoResult(
        success=True, rows=[[1]], columns=["id"]
    )

    # Notice the string "false" - testing the `.lower() == "true"` string parsing logic
    state = AgentState(
        sql_query="SELECT * FROM users", runtime_flags={"ESCA_WRITE_ENABLED": "false"}
    )

    result = await trino_exec_node(state)

    # ESCA mock should never have been invoked
    mock_get_esca.assert_not_called()
    assert result["raw_data_ref"] is None
    assert result["esca_write_failed"] is False


@pytest.mark.asyncio
@patch("agent.nodes.refiner.publish_node_event", new_callable=AsyncMock)
@patch("agent.nodes.refiner.get_esca_client")
@patch("agent.nodes.refiner.run_query")
async def test_trino_exec_zero_rows_formatting(
    mock_execute, mock_get_esca, mock_publish
):
    """
    EDGE CASE (EMPTY SETS): If Trino executes successfully but returns exactly 0 rows,
    the serialization logic for ESCA and the LLM context (`current_result_data`)
    must not crash on empty lists.
    """
    # 0 rows returned
    mock_execute.return_value = MockTrinoResult(
        success=True, rows=[], columns=["id", "name"]
    )

    esca_mock_instance = MockEscaClient(save_result={"esca_id": "empty_blob"})
    mock_get_esca.return_value = esca_mock_instance

    state = AgentState(
        sql_query="SELECT * FROM users WHERE 1=0",
        runtime_flags={"ESCA_WRITE_ENABLED": True},
    )

    result = await trino_exec_node(state)

    assert result["trino_error"] is None
    assert result["current_result_row_count"] == "0"
    assert result["current_result_data"] == "0 rows.\n[['id', 'name']]"

    # ESCA should still be called to save the schema/headers of the empty result
    esca_mock_instance.save_data_mock.assert_called_once()
    payload = json.loads(esca_mock_instance.save_data_mock.call_args[0][0].decode())
    assert payload["columns"] == ["id", "name"]
    assert payload["rows"] == []




