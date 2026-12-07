"""Loops that add nothing: a reviewer that keeps replying without a verdict, an agent that repeats one call,
and an agent that stops after a failed review."""

import itertools
from unittest.mock import patch

import pytest
from core.trino import TrinoExecutionResult
from langchain_core.messages import AIMessage

from agent.utils import query_result
from deep_agent.context import REMINDER_NAME
from deep_agent.middleware.repeat_guard import NOT_RUN_AGAIN_PREFIX
from deep_agent.agent import create_deep_agent
from tests.deep_agent.test_validator import QUESTION, ISSUE, _execute, _review, _run, _submit, _verdict

_ids = itertools.count()


def _reminder_texts(state):
    return [m.text for m in state["messages"] if getattr(m, "name", None) == REMINDER_NAME]


def _tool_texts(state, name):
    return [m.text for m in state["messages"] if m.type == "tool" and m.name == name]


# ── the reviewer ends instead of looping ─────────────────────────────────────

@pytest.mark.asyncio
async def test_reviewer_without_a_verdict_ends_after_one_reminder(scripted_model, policy_model):
    """The live case: prose, the reminder, then empty replies. The reviewer has no tools but its submit tool,
    so LangChain would call the model again and again; it now ends and the review is recorded as an error."""
    calls = []

    def reviewer(messages):
        calls.append(len(messages))
        assert len(calls) < 10, "the reviewer is looping"
        return AIMessage("verdict: fail, the weight is in pounds") if len(calls) == 1 else AIMessage("")

    # the main agent: its submit is reviewed again and refused (no verdict), then it stops in prose twice
    main = scripted_model(_execute(), _review(), _submit(), AIMessage("done"), AIMessage("done"))
    state = await _run(main, policy_model(reviewer))
    # each review ends after one reminder: the agent's own review (2 calls), then the review on submit (2 calls)
    assert len(calls) == 4
    assert {r["verdict"] for r in state["semantic_validations"]} == {"error"}


# ── after a failed review the reminder says what to do ───────────────────────

@pytest.mark.asyncio
async def test_reminder_after_a_failed_review_asks_to_fix_or_justify(scripted_model):
    main = scripted_model(_execute(), _review(), AIMessage("הבודק דחה, אני מוותר"), AIMessage("עדיין לא"))
    state = await _run(main, scripted_model(_verdict("fail", [ISSUE])))
    reminders = _reminder_texts(state)
    assert len(reminders) == 1
    assert "failed your SQL" in reminders[0] and "validation_response" in reminders[0]


@pytest.mark.asyncio
async def test_reminder_without_a_failed_review_is_the_plain_one(scripted_model):
    main = scripted_model(AIMessage("התשובה: 42"), AIMessage("התשובה: 42"))
    state = await _run(main, scripted_model())
    reminders = _reminder_texts(state)
    assert len(reminders) == 1 and "failed your SQL" not in reminders[0]


# ── an exact repeat of a call is not run again ───────────────────────────────

async def _run_with(trino, main, reviewer=None):
    """Like test_validator._run, with these Trino executions (its own fake Trino would replace them)."""
    agent = create_deep_agent(model=main, semantic_validation="always", validator_model=reviewer)
    with patch.object(query_result, "execute_query_counted", side_effect=trino):
        return await agent.ainvoke({"messages": [("user", QUESTION)]}, {"configurable": {"thread_id": "t"}})


def _trino_results(*results):
    """Executions in order; counts how many reached Trino."""
    seen = []

    def run(*args, **kwargs):
        seen.append(1)
        r = results[min(len(seen), len(results)) - 1]
        return r if r is not None else TrinoExecutionResult(success=True, rows=[[42]], columns=["n"], row_count=1,
                                                            query_id=f"q{next(_ids)}")
    return run, seen


@pytest.mark.asyncio
async def test_an_identical_successful_query_is_not_run_again(scripted_model):
    run, seen = _trino_results(None)
    main = scripted_model(_execute(call_id="e1"), _execute(call_id="e2"), _review(), _submit())
    state = await _run_with(run, main, scripted_model(_verdict("pass")))
    assert len(seen) == 1
    texts = _tool_texts(state, "execute_trino_query")
    assert texts[1].startswith(NOT_RUN_AGAIN_PREFIX)
    assert state["final_result"]["status"] == "matched"  # the first run still counts for the submit


@pytest.mark.asyncio
async def test_an_identical_query_that_failed_with_a_user_error_is_not_run_again(scripted_model):
    failed = TrinoExecutionResult(success=False, error_name="COLUMN_NOT_FOUND", error_type="USER_ERROR",
                                  error_message="Column 'x' cannot be resolved")
    run, seen = _trino_results(failed)
    main = scripted_model(_execute(call_id="e1"), _execute(call_id="e2"), AIMessage("נכשל"), AIMessage("נכשל"))
    state = await _run_with(run, main, scripted_model())
    assert len(seen) == 1
    assert _tool_texts(state, "execute_trino_query")[1].startswith(NOT_RUN_AGAIN_PREFIX)


@pytest.mark.asyncio
async def test_a_query_that_failed_on_the_connection_can_be_retried(scripted_model):
    down = TrinoExecutionResult(success=False, error_message="remaining connection slots are reserved")
    run, seen = _trino_results(down, None)
    main = scripted_model(_execute(call_id="e1"), _execute(call_id="e2"), _review(), _submit())
    state = await _run_with(run, main, scripted_model(_verdict("pass")))
    assert len(seen) == 2
    assert not any(t.startswith(NOT_RUN_AGAIN_PREFIX) for t in _tool_texts(state, "execute_trino_query"))


@pytest.mark.asyncio
async def test_a_second_review_of_the_same_sql_is_not_guarded(scripted_model):
    """`task` repeats legitimately: the same SQL is reviewed again after the checks it asked for."""
    run, _ = _trino_results(None)
    main = scripted_model(_execute(), _review(call_id="r1"), _review(call_id="r2"), _submit())
    state = await _run_with(run, main, scripted_model(_verdict("pass"), _verdict("pass", call_id="v2")))
    assert not any(t.startswith(NOT_RUN_AGAIN_PREFIX) for t in _tool_texts(state, "task"))
    assert len(state["semantic_validations"]) == 2


@pytest.mark.asyncio
async def test_a_changed_call_runs(scripted_model):
    run, seen = _trino_results(None)
    main = scripted_model(_execute(call_id="e1"), _execute("SELECT COUNT(*) AS n FROM orders WHERE 1 = 1", call_id="e2"),
                          _review(), _submit())
    await _run_with(run, main, scripted_model(_verdict("pass")))
    assert len(seen) == 2


# ── a review on submit that fails to run ─────────────────────────────────────

@pytest.mark.asyncio
async def test_a_review_that_raises_is_refused_and_the_resubmit_is_reviewed(scripted_model, policy_model):
    """The reviewer's model call fails: the run goes on (the agent resubmits), it doesn't end."""
    from deep_agent.answer.middleware import REVIEW_ERROR

    calls = []

    def reviewer(messages):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("model server error 500")
        return _verdict("pass")

    main = scripted_model(_execute(), _submit(), _submit(call_id="s2"))
    state = await _run(main, policy_model(reviewer))
    assert _tool_texts(state, "submit_answer") == [REVIEW_ERROR, "Answer received."]
    assert state["final_result"]["semantic_validation"]["verdict"] == "passed"


@pytest.mark.asyncio
async def test_a_review_that_raises_twice_accepts_the_answer_as_not_validated(scripted_model, policy_model):
    """A reviewer that keeps failing must not trap the agent in submit → error → submit."""
    def reviewer(messages):
        raise RuntimeError("model server error 500")

    main = scripted_model(_execute(), _submit(), _submit(call_id="s2"))
    state = await _run(main, policy_model(reviewer))
    final = state["final_result"]
    assert final["status"] == "matched"
    assert final["semantic_validation"]["verdict"] == "not_validated"
    assert "the review failed to run" in final["semantic_validation"]["reason"]


# ── the sync path reviews on submit too ──────────────────────────────────────

def test_the_sync_path_reviews_on_submit(scripted_model):
    from tests.deep_agent.test_validator import _fake_trino

    reviewer = scripted_model(_verdict("pass"))
    agent = create_deep_agent(model=scripted_model(_execute(), _submit()), semantic_validation="always",
                              validator_model=reviewer)
    with _fake_trino():
        state = agent.invoke({"messages": [("user", QUESTION)]}, {"configurable": {"thread_id": "sync"}})
    assert _tool_texts(state, "submit_answer") == ["Answer received."]
    assert len(reviewer.seen) == 1


@pytest.mark.asyncio
async def test_a_review_that_ends_without_a_verdict_twice_accepts_the_answer_as_not_validated(scripted_model, policy_model):
    """The same rule when the reviewer runs but never gives a verdict (prose, then an empty reply)."""
    from deep_agent.answer.middleware import REVIEW_FAILED_TO_RUN

    def reviewer(messages):
        return AIMessage("looks fine to me")  # never calls submit_verdict

    main = scripted_model(_execute(), _submit(), _submit(call_id="s2"))
    state = await _run(main, policy_model(reviewer))
    assert _tool_texts(state, "submit_answer") == [REVIEW_FAILED_TO_RUN, "Answer received."]
    final = state["final_result"]
    assert final["status"] == "matched" and final["semantic_validation"]["verdict"] == "not_validated"
