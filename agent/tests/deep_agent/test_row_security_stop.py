"""The deep agent stops when the same permission refusal comes back twice: rewording the SQL can't change it."""

import pytest
from core.trino import TrinoExecutionResult
from langchain_core.messages import AIMessage

from deep_agent.service import to_response
from tests.deep_agent.test_loops import _run_with as run_with
from tests.deep_agent.test_validator import _execute


def _refused(table="memory.demo.stations"):
    return TrinoExecutionResult(
        success=False,
        error_name="ROW_SECURITY_REFUSED",
        error_type="USER_ERROR",
        error_message=f"no access to {table}. This is a permission, not a query error: rewording the query will not change it",
    )


def _unavailable():
    return TrinoExecutionResult(
        success=False,
        error_name="ROW_SECURITY_REFUSED",
        error_type="USER_ERROR",
        error_message="permissions could not be checked; try again later",
    )


def _trino(*results):
    seen = []

    def run(*args, **kwargs):
        seen.append(1)
        return results[min(len(seen), len(results)) - 1]

    return run, seen


@pytest.mark.asyncio
async def test_second_refusal_of_the_same_table_ends_the_run(scripted_model):
    run, seen = _trino(_refused())
    main = scripted_model(
        _execute("SELECT count(*) FROM memory.demo.stations", call_id="e1"),
        _execute("SELECT * FROM memory.demo.stations LIMIT 5", call_id="e2"),
        AIMessage("never reached: the run must already be over"),
    )
    state = await run_with(run, main, scripted_model())
    assert len(seen) == 2
    final = state["final_result"]
    assert final["status"] == "no_answer"
    text = to_response("t", final, None, [])["summary"]
    assert "memory.demo.stations" in text and "no access" in text.lower()


@pytest.mark.asyncio
async def test_two_permission_checks_that_could_not_run_end_the_run(scripted_model):
    run, seen = _trino(_unavailable())
    main = scripted_model(
        _execute("SELECT 1 FROM memory.demo.incidents", call_id="e1"),
        _execute("SELECT 2 FROM memory.demo.incidents", call_id="e2"),
        AIMessage("never reached"),
    )
    state = await run_with(run, main, scripted_model())
    assert len(seen) == 2
    assert (
        "try again later"
        in to_response("t", state["final_result"], None, [])["summary"]
    )


@pytest.mark.asyncio
async def test_one_refusal_does_not_end_the_run(scripted_model):
    """The first refusal may be a table the model can replace with another."""
    ok = TrinoExecutionResult(
        success=True, rows=[[42]], columns=["n"], row_count=1, query_id="q-ok"
    )
    run, seen = _trino(_refused(), ok)
    main = scripted_model(
        _execute("SELECT count(*) FROM memory.demo.stations", call_id="e1"),
        _execute("SELECT count(*) FROM memory.demo.incidents", call_id="e2"),
        AIMessage("done"),
        AIMessage("done"),
    )
    await run_with(run, main, scripted_model())
    assert len(seen) == 2  # the second query ran: no early stop


@pytest.mark.asyncio
async def test_different_tables_refused_once_each_do_not_end_the_run(scripted_model):
    ok = TrinoExecutionResult(
        success=True, rows=[[1]], columns=["n"], row_count=1, query_id="q-ok2"
    )
    run, seen = _trino(
        _refused("memory.demo.stations"), _refused("memory.demo.units"), ok
    )
    main = scripted_model(
        _execute("SELECT 1 FROM memory.demo.stations", call_id="e1"),
        _execute("SELECT 1 FROM memory.demo.units", call_id="e2"),
        _execute("SELECT 1 FROM memory.demo.incidents", call_id="e3"),
        AIMessage("done"),
        AIMessage("done"),
    )
    await run_with(run, main, scripted_model())
    assert len(seen) == 3


@pytest.mark.asyncio
async def test_a_catalog_withheld_by_row_security_is_a_plain_message_not_a_crash(
    scripted_model, fake_catalog
):
    from agent.row_security import CatalogRefused
    from deep_agent.agent import create_deep_agent
    from deep_agent.service import run_deep_chat

    fake_catalog.get_catalog_prompt.side_effect = CatalogRefused(
        "permissions could not be checked; try again later"
    )
    model = scripted_model(AIMessage("never reached"))
    agent = create_deep_agent(model=model)
    response = await run_deep_chat(
        connection_id=1, query="q", thread_id="ron-1", agent=agent
    )
    assert model.seen == []  # the model is never called without a catalog
    assert "try again later" in response["summary"] and not response.get("error")
