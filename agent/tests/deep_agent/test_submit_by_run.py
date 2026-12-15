"""Submitting by run (execution_id), re-review after checks, and refusals that never repeat.

The loops these replace, seen live: a retyped SQL that differs from what ran (cut off, quotes or an alias
dropped) refused as "has not run" again and again; checks the reviewer asked for that ran but were never
reviewed; a failed review the agent kept resubmitting into."""

import pytest
from langchain_core.messages import AIMessage

from deep_agent.answer.middleware import RESUBMITTED_UNCHANGED
from deep_agent.answer.schema import ANSWER_RECEIVED
from deep_agent.answer.verification import execution_id
from tests.deep_agent.test_validator import (
    ISSUE,
    SQL,
    _call,
    _execute,
    _review,
    _run,
    _submit,
    _submit_results,
    _together,
    _verdict,
)

CHECK = "SELECT COUNT(DISTINCT order_id) AS n FROM orders WHERE status = 'shipped'"
OTHER = "SELECT COUNT(*) AS n FROM orders"


def _needs_check(call_id="v1"):
    return _call("submit_verdict", {"verdict": "needs_check", "issues": [], "checks": [CHECK]}, call_id)


def _submit_id(exec_id, call_id="s1", **extra):
    return _call("submit_answer", {"execution_id": exec_id, "explanation_he": "x", "confidence": "high", **extra},
                 call_id)


# ── submitting by run ─────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_the_result_carries_the_execution_id_and_submitting_it_answers_with_that_run(scripted_model):
    state = await _run(scripted_model(_execute(), _submit()), scripted_model(_verdict("pass")))
    shown = [m.text for m in state["messages"] if m.type == "tool" and m.name == "execute_trino_query"][0]
    assert f'"execution_id":"{execution_id(SQL)}"' in shown
    assert state["final_result"]["sql"] == SQL and state["final_result"]["status"] == "matched"


@pytest.mark.asyncio
async def test_an_unknown_execution_id_is_refused_with_the_turns_runs(scripted_model):
    """The agent names a run that didn't happen (e.g. a typo): it is told which runs exist and picks one."""
    main = scripted_model(_execute(), _execute(OTHER, "e2"), _submit_id("ex_typo00"), _submit(SQL, "s2"))
    state = await _run(main, scripted_model(_verdict("pass")))
    refusal, accepted = _submit_results(state)
    assert '"ex_typo00"' in refusal and execution_id(SQL) in refusal and execution_id(OTHER) in refusal
    assert accepted == ANSWER_RECEIVED and state["final_result"]["sql"] == SQL


@pytest.mark.asyncio
async def test_a_run_blocked_as_a_repeat_can_still_be_submitted(scripted_model):
    """The loop seen live: the SQL is run again, answered "not run again" — its first run is what gets submitted."""
    main = scripted_model(_execute(), _execute(call_id="e2"), _submit())
    state = await _run(main, scripted_model(_verdict("pass")))
    assert _submit_results(state) == [ANSWER_RECEIVED]


@pytest.mark.asyncio
async def test_runs_in_one_message_each_get_their_id(scripted_model):
    main = scripted_model(_together(_execute(), _execute(OTHER, "e2")), _submit(OTHER))
    state = await _run(main, scripted_model(_verdict("pass")))
    ids = {r["execution_id"] for r in state["executed_queries"]}
    assert ids == {execution_id(SQL), execution_id(OTHER)}
    assert state["final_result"]["sql"] == OTHER


# ── checks: reviewed again once they ran ─────────────────────────────────────

@pytest.mark.asyncio
async def test_after_the_checks_run_the_same_run_is_reviewed_again_with_their_results(scripted_model):
    reviewer = scripted_model(_needs_check(), _verdict("pass", call_id="v2"))
    main = scripted_model(_execute(), _submit(), _execute(CHECK, "e2"), _submit(SQL, "s2"))
    state = await _run(main, reviewer)
    first, second = _submit_results(state)
    assert first.startswith("Not submitted: the semantic-validator asks for these checks") and second == ANSWER_RECEIVED
    assert len(reviewer.seen) == 2
    second_input = "\n".join(m.text for m in reviewer.seen[1])
    assert "Queries the analyst ran since, with their real results" in second_input and CHECK in second_input
    assert state["final_result"]["semantic_validation"]["verdict"] == "passed"


@pytest.mark.asyncio
async def test_submitting_again_without_running_the_checks_delivers_not_validated(scripted_model):
    reviewer = scripted_model(_needs_check())
    state = await _run(scripted_model(_execute(), _submit(), _submit(SQL, "s2")), reviewer)
    first, second = _submit_results(state)
    assert first.startswith("Not submitted: the semantic-validator asks for these checks") and second == ANSWER_RECEIVED
    assert len(reviewer.seen) == 1
    review = state["final_result"]["semantic_validation"]
    assert review["verdict"] == "not_validated" and review["reason"] == "checks were requested and not reviewed again"


@pytest.mark.asyncio
async def test_checks_asked_through_task_are_refused_once_before_delivering(scripted_model):
    """The agent's own review asked for checks; its first submit is refused with them (it may not have read them)."""
    reviewer = scripted_model(_needs_check())
    state = await _run(scripted_model(_execute(), _review(), _submit(), _submit(SQL, "s2")), reviewer)
    first, second = _submit_results(state)
    assert first.startswith("Not submitted: the semantic-validator asks for these checks") and second == ANSWER_RECEIVED


# ── a failed review: fix, dispute, or insist ─────────────────────────────────

@pytest.mark.asyncio
async def test_a_fail_resubmitted_unchanged_is_delivered_as_disputed(scripted_model):
    """The loop seen live (e.g. the reviewer wrongly reads 3pm as 13:00): the agent resubmits the same run."""
    reviewer = scripted_model(_verdict("fail", [ISSUE]))
    state = await _run(scripted_model(_execute(), _submit(), _submit(SQL, "s2")), reviewer)
    first, second = _submit_results(state)
    assert first.startswith("Not submitted: the semantic-validator failed this SQL") and "disputed" in first
    assert second == ANSWER_RECEIVED and len(reviewer.seen) == 1
    review = state["final_result"]["semantic_validation"]
    assert review["verdict"] == "disputed" and review["reason"] == RESUBMITTED_UNCHANGED
    assert review["issues"] == [ISSUE]                       # the user sees what the reviewer objected to


@pytest.mark.asyncio
async def test_a_fail_disputed_with_a_reason_is_delivered_with_it(scripted_model):
    reviewer = scripted_model(_verdict("fail", [ISSUE]))
    main = scripted_model(_execute(), _submit(), _submit(SQL, "s2", validation_response="הספירה נכונה"))
    state = await _run(main, reviewer)
    review = state["final_result"]["semantic_validation"]
    assert review["verdict"] == "disputed" and review["response"] == "הספירה נכונה"


@pytest.mark.asyncio
async def test_a_fail_fixed_by_a_new_run_is_reviewed_and_accepted(scripted_model):
    reviewer = scripted_model(_verdict("fail", [ISSUE]), _verdict("pass", call_id="v2"))
    main = scripted_model(_execute(), _submit(), _execute(OTHER, "e2"), _submit(OTHER, "s2"))
    state = await _run(main, reviewer)
    assert _submit_results(state)[-1] == ANSWER_RECEIVED and len(reviewer.seen) == 2
    assert state["final_result"]["sql"] == OTHER and state["final_result"]["semantic_validation"]["verdict"] == "passed"


@pytest.mark.asyncio
async def test_a_refusal_never_repeats_for_the_same_run(scripted_model):
    """Whatever the agent does, the same refusal never comes twice for the same run and review."""
    reviewer = scripted_model(_verdict("fail", [ISSUE]))
    main = scripted_model(_execute(), *[_submit(SQL, f"s{i}") for i in range(4)], AIMessage("x"), AIMessage("x"))
    state = await _run(main, reviewer)
    results = _submit_results(state)
    assert sum(r.startswith("Not submitted") for r in results) == 1 and results[-1] == ANSWER_RECEIVED


def test_an_id_copied_with_quotes_or_case_still_finds_its_run():
    from deep_agent.answer.verification import find_execution

    record = {"execution_id": execution_id(SQL), "submitted_sql": SQL}
    for copied in (execution_id(SQL), f'"{execution_id(SQL)}"', f"`{execution_id(SQL)}`", f" {execution_id(SQL).upper()} "):
        assert find_execution(copied, [record]) is record
    assert find_execution("ex_000000", [record]) is None and find_execution(None, [record]) is None
