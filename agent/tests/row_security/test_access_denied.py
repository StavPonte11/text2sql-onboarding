"""The structured agent stops, and says why, when the same table is refused twice."""

import asyncio
from types import SimpleNamespace

from agent.graph import access_denied_node, route_refiner_subagent
from agent.row_security import UNAVAILABLE, refusal_key
from agent.nodes import refiner

REFUSAL = "ROW_SECURITY_REFUSED: no access to memory.demo.incidents. Rewording the query will not change it"


def run_node(monkeypatch, error, history):
    monkeypatch.setattr(
        refiner,
        "run_query",
        lambda sql: SimpleNamespace(success=False, error_message=error),
    )

    async def nothing(*args):
        return None

    monkeypatch.setattr(refiner, "publish_node_event", nothing)
    state = {
        "sql_query": "SELECT 1 FROM memory.demo.incidents",
        "attempt_history": history,
        "refinement_count": len(history),
    }
    return asyncio.run(refiner.trino_exec_node(state))


def test_the_first_refusal_is_a_normal_failure(monkeypatch):
    assert run_node(monkeypatch, REFUSAL, [])["access_denied"] is None


def test_the_same_table_refused_again_stops_the_run(monkeypatch):
    earlier = [{"sql": "x", "success": False, "error": REFUSAL}]
    assert (
        run_node(monkeypatch, REFUSAL, earlier)["access_denied"]
        == "memory.demo.incidents"
    )


def test_a_different_table_refused_is_still_recoverable(monkeypatch):
    earlier = [
        {
            "sql": "x",
            "success": False,
            "error": REFUSAL.replace("incidents", "all_incidents"),
        }
    ]
    assert run_node(monkeypatch, REFUSAL, earlier)["access_denied"] is None


def test_other_failures_never_stop_the_run(monkeypatch):
    earlier = [{"sql": "x", "success": False, "error": "COLUMN_NOT_FOUND"}] * 3
    assert run_node(monkeypatch, "COLUMN_NOT_FOUND", earlier)["access_denied"] is None


UNKNOWN_USER = "ROW_SECURITY_REFUSED: permissions could not be checked; try again later"


def test_permissions_that_cannot_be_checked_stop_the_run_when_repeated(monkeypatch):
    earlier = [{"sql": "x", "success": False, "error": UNKNOWN_USER}]
    assert run_node(monkeypatch, UNKNOWN_USER, [])["access_denied"] is None
    assert run_node(monkeypatch, UNKNOWN_USER, earlier)["access_denied"] == UNAVAILABLE
    assert (
        "try again later"
        in access_denied_node({"access_denied": UNAVAILABLE})["summary"].lower()
    )


def test_refusal_key_tells_the_two_apart():
    assert refusal_key(UNKNOWN_USER) == UNAVAILABLE
    assert refusal_key(REFUSAL) == "memory.demo.incidents"
    assert (
        refusal_key("no verified user for this query") is None
    )  # not a refusal we recognise


def test_a_stopped_run_goes_to_the_message_not_to_escalation():
    assert (
        route_refiner_subagent(
            {"access_denied": "memory.demo.incidents", "trino_error": "x"}
        )
        == "access_denied"
    )
    summary = access_denied_node({"access_denied": "memory.demo.incidents"})["summary"]
    assert "memory.demo.incidents" in summary and "no access" in summary.lower()
