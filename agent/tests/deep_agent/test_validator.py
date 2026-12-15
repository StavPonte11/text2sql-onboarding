"""Independent semantic review (deep_agent.validator) and the two approvals submit_answer needs.

The agent runs the SQL, has the `semantic-validator` subagent review it, then submits. submit_answer
only checks the records: the SQL ran this turn, and the reviewer passed it (or the agent disputes).
"""

import itertools
import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from core.trino import TrinoExecutionResult
from langchain_core.messages import AIMessage

from agent.utils import query_result

from deep_agent.agent import create_deep_agent
from deep_agent.answer.middleware import (
    NOT_REVIEWED,
    SKIPPED_ANSWERED,
    SKIPPED_WITH_SUBMIT,
)
from deep_agent.answer.render import render_markdown
from deep_agent.answer.schema import ANSWER_RECEIVED, answer_schema
from deep_agent.answer.verification import execution_id, normalize_sql, validation_summary
from deep_agent.observability import run_metrics
from deep_agent.validator.reviewer import SubmitVerdict, parse_brief, review_request
from tests.deep_agent.conftest import system_text

SQL = "SELECT COUNT(*) AS n FROM orders WHERE status = 'shipped'"
FIXED = "SELECT COUNT(DISTINCT order_id) AS n FROM orders WHERE status = 'shipped'"
QUESTION = "כמה הזמנות נשלחו?"
ISSUE = {"problem": "סופרים שורות ולא הזמנות", "evidence": "COUNT(*)=42 אבל COUNT(DISTINCT order_id)=40"}
_ids = itertools.count()


def _trino(*args, **kwargs):
    """A successful execution with a fresh query id per run, like real Trino."""
    return TrinoExecutionResult(success=True, rows=[[42]], columns=["n"], row_count=1, query_id=f"q{next(_ids)}")


@contextmanager
def _fake_trino():
    """Every execution in the run — never the real Trino."""
    with patch.object(query_result, "execute_query_counted", side_effect=_trino):
        yield


def _call(name, args, call_id):
    return AIMessage("", tool_calls=[{"name": name, "args": args, "id": call_id}])


def _execute(sql=SQL, call_id="e1", **extra):
    return _call("execute_trino_query", {"sql": sql, **extra}, call_id)


def _review(sql=SQL, call_id="r1", prose=""):
    brief = f"{prose}\n```sql\n{sql}\n```\nAssumptions:\n- הזמנה = שורה בטבלה"
    return _call("task", {"description": brief, "subagent_type": "semantic-validator"}, call_id)


def _submit(sql=SQL, call_id="s1", **extra):
    """Submit the run of `sql` — by its execution_id, as the model does."""
    return _call("submit_answer", {"execution_id": execution_id(sql), "explanation_he": "מספר ההזמנות שנשלחו",
                                   "confidence": "high", **extra},
                 call_id)


def _verdict(verdict, issues=(), call_id="v1"):
    return _call("submit_verdict", {"verdict": verdict, "issues": list(issues)}, call_id)


async def _run(main, reviewer=None, mode="always", question=QUESTION, thread="t", run_mode=None, **kwargs):
    agent = create_deep_agent(model=main, semantic_validation=mode, validator_model=reviewer, mode=run_mode, **kwargs)
    with _fake_trino():
        return await agent.ainvoke({"messages": [("user", question)]}, {"configurable": {"thread_id": thread}})


def _texts(messages):
    return "\n".join(m.text for m in messages)


# Refusals of a submission that names no run of this turn (nothing ran yet / no run has that execution_id)
NO_RUN_YET = "Not submitted: no query has run successfully in this turn"
UNKNOWN_RUN = "Not submitted: no successful execute_trino_query run of this turn has execution_id"


def _refused_then_accepted(results, refusal):
    return len(results) == 2 and results[0].startswith(refusal) and results[1] == ANSWER_RECEIVED


def _submit_results(state):
    return [m.text for m in state["messages"] if m.type == "tool" and m.name == "submit_answer"]


# ── the happy path: run → review → submit ────────────────────────────────────

@pytest.mark.asyncio
async def test_run_review_submit_is_accepted(scripted_model):
    main = scripted_model(_execute(), _review(), _submit())
    state = await _run(main, scripted_model(_verdict("pass")))
    assert _submit_results(state) == [ANSWER_RECEIVED]
    final = state["final_result"]
    assert final["status"] == "matched" and final["executed"] is True
    assert final["semantic_validation"]["verdict"] == "passed" and final["semantic_validation"]["reviewed_final_sql"]


@pytest.mark.asyncio
async def test_reviewer_input_is_built_from_facts_not_the_brief(scripted_model):
    main = scripted_model(_execute(), _review(prose="my private reasoning: I already checked it, it is fine"), _submit())
    reviewer = scripted_model(_verdict("pass"))
    await _run(main, reviewer)

    seen = reviewer.seen[0]
    review = _texts(seen)
    assert QUESTION in review                                              # the user's own words, from the thread
    assert SQL in review and "[42]" in review                              # the SQL and its recorded rows
    assert "claims to check, not facts" in review and "הזמנה = שורה בטבלה" in review
    assert "my private reasoning" not in review and "already checked" not in review   # the brief's prose is dropped
    assert '"catalog"."schema"."orders"' in review                          # the catalog, as for every call
    user = [m for m in seen if m.type == "human"][0]
    assert user.text.startswith("[Today")                                   # the date, on the built input


# ── submit_answer checks the two approvals ───────────────────────────────────

@pytest.mark.asyncio
async def test_submit_without_running_is_refused(scripted_model):
    main = scripted_model(_review(), _submit(), _execute(), _review(call_id="r2"), _submit(call_id="s2"))
    reviewer = scripted_model(_verdict("pass"), _verdict("pass", call_id="v2"))
    state = await _run(main, reviewer)
    assert _refused_then_accepted(_submit_results(state), NO_RUN_YET)
    assert state["final_result"]["status"] == "matched"


@pytest.mark.asyncio
async def test_submit_without_review_is_reviewed_on_submit(scripted_model):
    """Serving: an unreviewed submission isn't refused — submit_answer runs the reviewer on it."""
    reviewer = scripted_model(_verdict("pass"))
    state = await _run(scripted_model(_execute(), _submit()), reviewer)
    assert _submit_results(state) == [ANSWER_RECEIVED]
    assert len(reviewer.seen) == 1
    assert state["final_result"]["semantic_validation"]["verdict"] == "passed"


@pytest.mark.asyncio
async def test_a_failed_review_on_submit_returns_its_issues(scripted_model):
    reviewer = scripted_model(_verdict("fail", [ISSUE]), _verdict("pass", call_id="v2"))
    main = scripted_model(_execute(), _submit(), _execute(FIXED, "e2"), _submit(FIXED, "s2"))
    state = await _run(main, reviewer)
    results = _submit_results(state)
    assert results[0].startswith("Not submitted: the semantic-validator failed this SQL") and ISSUE["problem"] in results[0]
    assert "it is reviewed when you submit" in results[0]
    assert results[1] == ANSWER_RECEIVED and state["final_result"]["sql"] == FIXED


@pytest.mark.asyncio
async def test_sql_changed_after_review_is_reviewed_again(scripted_model):
    """A pass for one SQL doesn't approve another: the changed SQL is reviewed when it is submitted."""
    main = scripted_model(_execute(), _execute(FIXED, "e2"), _review(), _submit(FIXED))
    reviewer = scripted_model(_verdict("pass"), _verdict("pass", call_id="v2"))
    state = await _run(main, reviewer)
    assert _submit_results(state) == [ANSWER_RECEIVED]
    assert len(reviewer.seen) == 2
    assert state["final_result"]["sql"] == FIXED and state["final_result"]["semantic_validation"]["verdict"] == "passed"


@pytest.mark.asyncio
async def test_failed_review_refuses_submit_and_the_fix_is_reviewed(scripted_model):
    main = scripted_model(_execute(), _review(), _submit(), _execute(FIXED, "e2"), _review(FIXED, "r2"),
                          _submit(FIXED, "s2"))
    reviewer = scripted_model(_verdict("fail", [ISSUE]), _verdict("pass", call_id="v2"))
    state = await _run(main, reviewer)

    refusal = _submit_results(state)[0]
    assert refusal.startswith("Not submitted: the semantic-validator failed") and ISSUE["problem"] in refusal
    final = state["final_result"]
    assert final["sql"] == FIXED and final["semantic_validation"]["verdict"] == "passed"
    assert final["semantic_validation"]["rounds"] == 2


@pytest.mark.asyncio
async def test_submitting_a_failed_sql_with_a_justification_is_a_dispute(scripted_model):
    main = scripted_model(_execute(), _review(), _submit(validation_response="כל שורה היא הזמנה אחת"))
    state = await _run(main, scripted_model(_verdict("fail", [ISSUE])))
    review = state["final_result"]["semantic_validation"]
    assert review["verdict"] == "disputed" and review["issues"] == [ISSUE]
    assert review["response"] == "כל שורה היא הזמנה אחת"
    shown = render_markdown(state["final_result"])
    assert "בדיקה עצמאית העלתה הסתייגות" in shown and "תגובת הסוכן" in shown


@pytest.mark.asyncio
async def test_review_limit_accepts_an_unreviewed_sql_as_not_validated(scripted_model, monkeypatch):
    from agent.config import settings

    monkeypatch.setattr(settings, "DEEP_AGENT_VALIDATOR_MAX_ROUNDS", 1)
    main = scripted_model(_execute(), _review(), _execute(FIXED, "e2"), _submit(FIXED))
    state = await _run(main, scripted_model(_verdict("fail", [ISSUE])))
    review = state["final_result"]["semantic_validation"]
    assert state["final_result"]["sql"] == FIXED
    assert review["verdict"] == "not_validated" and review["reason"] == "review limit reached (1)"


@pytest.mark.asyncio
async def test_brief_without_a_sql_block_cannot_approve_anything(scripted_model):
    no_sql = _call("task", {"description": "please check my count query", "subagent_type": "semantic-validator"}, "r1")
    main = scripted_model(_execute(), no_sql, _submit())
    reviewer = scripted_model(_verdict("fail", [{"problem": "no SQL", "evidence": "-"}]), _verdict("pass", call_id="v2"))
    state = await _run(main, reviewer)
    assert "none was provided" in _texts(reviewer.seen[0])
    assert _submit_results(state) == [ANSWER_RECEIVED] and len(reviewer.seen) == 2  # approved by the review on submit
    assert state["final_result"]["semantic_validation"]["verdict"] == "passed"


@pytest.mark.asyncio
async def test_off_mode_still_requires_that_the_sql_ran(scripted_model):
    main = scripted_model(_submit(), _execute(), _submit(call_id="s2"))
    state = await _run(main, mode="off")
    assert _refused_then_accepted(_submit_results(state), NO_RUN_YET)
    assert state["final_result"]["status"] == "matched"
    assert state["final_result"]["semantic_validation"] is None  # review off


@pytest.mark.asyncio
async def test_reviewer_sees_context_rows_and_the_total(scripted_model, monkeypatch):
    """The reviewer reads at most CONTEXT_MAX_ROWS rows of the result, with its real size."""
    monkeypatch.setattr(query_result.settings, "CONTEXT_MAX_ROWS", 10)
    big = TrinoExecutionResult(success=True, rows=[[i] for i in range(100)], columns=["n"], row_count=100,
                               total_rows=6000, total_rows_exact=True, query_id="big")
    reviewer = scripted_model(_verdict("pass"))
    main = scripted_model(_execute(), _review(), _submit())
    agent = create_deep_agent(model=main, semantic_validation="always", validator_model=reviewer)
    with patch.object(query_result, "execute_query_counted", return_value=big):
        state = await agent.ainvoke({"messages": [("user", QUESTION)]}, {"configurable": {"thread_id": "s"}})
    request = "\n".join(m.text for m in reviewer.seen[0] if m.type == "human")
    assert "6,000 rows in total; showing the first 10." in request
    assert "[9]" in request and "[10]" not in request
    assert "The result has 6,000 rows (you see the first 10)" in request
    assert state["final_result"]["status"] == "matched" and len(state["final_result"]["result"]["rows"]) == 100


# ── strict submit: no fallback ────────────────────────────────────────────────

ANSWER_AS_TEXT = json.dumps({"execution_id": execution_id(SQL), "explanation_he": "x", "confidence": "high"})


@pytest.mark.asyncio
async def test_training_mode_has_no_recovery_or_reminder(scripted_model):
    state = await _run(scripted_model(_execute(), AIMessage(ANSWER_AS_TEXT)), mode="off", run_mode="training")
    assert state["final_result"]["status"] == "no_answer"
    assert not [m for m in state["messages"] if getattr(m, "name", None) == "submit_reminder"]


@pytest.mark.asyncio
async def test_default_submit_fallback_recovers_an_answer_written_as_text(scripted_model):
    state = await _run(scripted_model(_execute(), AIMessage(ANSWER_AS_TEXT)), mode="off")
    assert state["final_result"]["status"] == "matched" and state["final_result"]["recovered_from_text"] is True


# ── the reviewer and its records ─────────────────────────────────────────────

def test_parse_brief_takes_only_the_sql_and_the_bullets():
    sql, assumptions = parse_brief("I'm confident.\n```sql\nSELECT 1\n```\nAssumptions:\n- a\n* b\n1. c\nMore prose.")
    assert sql == "SELECT 1" and assumptions == ["a", "b", "c"]
    assert parse_brief("no sql here") == (None, [])


def test_review_request_marks_earlier_messages_and_missing_runs():
    text = review_request(["כמה טיסות יצאו מצרפת?", "ומאיטליה?"], SQL, [], [])
    assert "Earlier user messages" in text and "כמה טיסות יצאו מצרפת?" in text
    assert "Current user request\nומאיטליה?" in text
    assert "has not run in this turn" in text and "(none stated)" in text


@pytest.mark.asyncio
async def test_follow_up_turn_gives_the_reviewer_the_earlier_question(scripted_model):
    main = scripted_model(_execute(), _review(), _submit(), _execute(FIXED, "e2"), _review(FIXED, "r2"),
                          _submit(FIXED, "s2"))
    reviewer = scripted_model(_verdict("pass"), _verdict("pass", call_id="v2"))
    agent = create_deep_agent(model=main, semantic_validation="always", validator_model=reviewer)
    config = {"configurable": {"thread_id": "follow-up"}}
    with _fake_trino():
        await agent.ainvoke({"messages": [("user", QUESTION)]}, config)
        state = await agent.ainvoke({"messages": [("user", "ובלי כפילויות?")]}, config)
    second = _texts(reviewer.seen[1])
    assert "Earlier user messages" in second and QUESTION in second and "ובלי כפילויות?" in second
    assert state["final_result"]["semantic_validation"]["rounds"] == 1  # counted per turn


def test_fail_verdict_needs_evidence():
    with pytest.raises(ValueError):
        SubmitVerdict(verdict="fail", issues=[])
    assert SubmitVerdict(verdict="pass").issues == []


def test_validation_response_only_exists_when_review_is_required():
    assert "validation_response" in answer_schema(False, True).model_fields
    assert "validation_response" not in answer_schema(False, False).model_fields


def test_defaults():
    from agent.config import AgentSettings

    assert AgentSettings.model_fields["DEEP_AGENT_MODE"].default == "serving"
    assert AgentSettings.model_fields["DEEP_AGENT_SEMANTIC_VALIDATION"].default is None  # by mode
    assert "DEEP_AGENT_STRICT_SUBMIT" not in AgentSettings.model_fields                  # replaced by the mode


def test_summary_looks_at_the_review_of_the_final_sql():
    records = [{"id": "1", "verdict": "pass", "sql": normalize_sql(SQL), "issues": []},
               {"id": "2", "verdict": "fail", "sql": normalize_sql(FIXED), "issues": [ISSUE]}]
    assert validation_summary(records, SQL)["verdict"] == "passed"     # not the later review of another SQL
    assert validation_summary(records, FIXED)["verdict"] == "failed"
    assert validation_summary([], SQL)["reason"] == "no review of the final SQL"
    assert validation_summary(None, SQL) is None                       # review off
    passed = run_metrics([], 1.0, {"semantic_validation": validation_summary(records, SQL)})
    assert passed.semantic_validation_passed is True and passed.validation_rounds == 2


# ── unchanged harness behaviour ──────────────────────────────────────────────

@pytest.mark.asyncio
async def test_parallel_general_purpose_tasks_do_not_collide(policy_model):
    """Every subagent returns the parent's state keys; two in one step must not be rejected."""
    def main_policy(messages):
        if not [m for m in messages if m.type == "tool"]:
            return AIMessage("", tool_calls=[
                {"name": "task", "id": f"g{i}", "args": {"description": "look", "subagent_type": "general-purpose"}}
                for i in (1, 2)])
        return AIMessage("done")

    agent = create_deep_agent(model=policy_model(main_policy), semantic_validation="off")
    state = await agent.ainvoke({"messages": [("user", "q")]}, {"configurable": {"thread_id": "gp"}})
    assert [m.name for m in state["messages"] if m.type == "tool"][:2] == ["task", "task"]


def test_reminder_is_not_the_users_words():
    from langchain_core.messages import HumanMessage

    from deep_agent.context import REMINDER_NAME, current_turn

    messages = [HumanMessage("the question"), AIMessage("text"), HumanMessage("submit!", name=REMINDER_NAME)]
    assert current_turn(messages) == messages[1:]


@pytest.mark.asyncio
async def test_on_demand_offers_the_reviewer_but_submit_only_needs_a_run(scripted_model):
    main = scripted_model(_execute(), _submit())
    state = await _run(main, scripted_model(), mode="on_demand")
    assert _submit_results(state) == [ANSWER_RECEIVED]
    review = state["final_result"]["semantic_validation"]
    assert review["verdict"] == "not_validated" and review["reason"] == "no review of the final SQL"
    text = _texts(main.seen[0])
    assert "## Before you submit (required)" in text and "## Submitting (reviewed)" not in text  # nothing reviews here


@pytest.mark.asyncio
async def test_on_demand_review_is_reported_when_the_agent_asks_for_it(scripted_model):
    main = scripted_model(_execute(), _review(), _submit())
    state = await _run(main, scripted_model(_verdict("pass")), mode="on_demand")
    assert state["final_result"]["semantic_validation"]["verdict"] == "passed"


@pytest.mark.asyncio
async def test_on_demand_failed_review_still_reaches_the_user(scripted_model):
    main = scripted_model(_execute(), _review(), _submit())
    state = await _run(main, scripted_model(_verdict("fail", [ISSUE])), mode="on_demand")
    assert _submit_results(state) == [ANSWER_RECEIVED]  # on_demand: a failed review doesn't block submit
    review = state["final_result"]["semantic_validation"]
    assert review["verdict"] == "failed" and review["issues"][0]["problem"] == ISSUE["problem"]
    assert ISSUE["problem"] in render_markdown(state["final_result"])


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, offered", [("always", True), ("on_demand", True), ("off", False)])
async def test_modes_offer_the_reviewer(scripted_model, mode, offered):
    main = scripted_model(_execute(), _submit(), _review(), _submit(call_id="s2"))
    reviewer = scripted_model(_verdict("pass"))
    await _run(main, reviewer, mode=mode)
    task_tool = next((t for t in main.bound_tool_names[0] if t == "task"), None)
    assert task_tool == "task"  # general-purpose is always there
    assert ("semantic-validator" in _texts(main.seen[0])) is offered


def _needs_check(checks, call_id="v1"):
    return _call("submit_verdict", {"verdict": "needs_check", "checks": checks}, call_id)


CHECK = "SELECT COUNT(DISTINCT order_id) FROM orders"


@pytest.mark.asyncio
async def test_needs_check_sends_the_agent_to_run_it_and_the_reviewer_sees_the_result(scripted_model):
    main = scripted_model(_execute(), _review(), _submit(), _execute(CHECK, "e2"), _review(call_id="r2"),
                          _submit(call_id="s2"))
    reviewer = scripted_model(_needs_check(["check whether order_id repeats across rows"]),
                              _verdict("pass", call_id="v2"))
    state = await _run(main, reviewer)

    refusal = _submit_results(state)[0]
    assert refusal.startswith("Not submitted: the semantic-validator asks for these checks")
    assert "order_id repeats" in refusal
    second = _texts(reviewer.seen[1])
    assert "Checks you asked for in your previous review" in second and "order_id repeats" in second
    assert CHECK in second and "[42]" in second                     # the check's real recorded result
    final = state["final_result"]
    assert final["semantic_validation"]["verdict"] == "passed" and final["semantic_validation"]["rounds"] == 2


@pytest.mark.asyncio
async def test_the_reviewer_has_no_sql_tools(scripted_model):
    reviewer = scripted_model(_verdict("pass"))
    await _run(scripted_model(_execute(), _review(), _submit()), reviewer)
    assert reviewer.bound_tool_names[0] == ["submit_verdict"]


def test_needs_check_requires_named_checks():
    with pytest.raises(ValueError):
        SubmitVerdict(verdict="needs_check")
    assert SubmitVerdict(verdict="needs_check", checks=["x"]).checks == ["x"]


def test_pending_checks_without_new_queries_are_shown_as_none():
    records = [{"verdict": "needs_check", "checks": ["c1"], "after_execution": 1}]
    executed = [{"submitted_sql": SQL, "executed_sql": SQL, "columns": ["n"], "rows": [[42]], "total_rows": 1,
                 "total_rows_exact": True}]
    text = review_request([QUESTION], SQL, [], executed, records)
    assert "- c1" in text and "Queries the analyst ran since\n(none)" in text



def test_parse_brief_ignores_an_inline_mention_of_a_sql_block():
    brief = ("Provide the SQL in a ```sql block``` and list assumptions. Also ```sql``` here.\n"
             "```sql\nSELECT 1\n```\n- a")
    assert parse_brief(brief) == ("SELECT 1", ["a"])


@pytest.mark.parametrize("sql, expected", [
    ("SELECT a FROM t ORDER BY b DESC LIMIT 1", "it ends with LIMIT 1"),
    ("WITH r AS (SELECT a, row_number() OVER (ORDER BY b DESC) rn FROM t) SELECT a FROM r WHERE rn = 1", "row_number()"),
    ("SELECT max_by(a, b) FROM t", "max_by"),
])
def test_notes_flag_sql_that_keeps_a_single_row(sql, expected):
    from deep_agent.validator.reviewer import answer_notes

    notes = answer_notes(sql, None)
    assert len(notes) == 1 and expected in notes[0] and "ties" in notes[0]


def test_notes_flag_cut_off_and_empty_results_and_stay_quiet_otherwise():
    from deep_agent.validator.reviewer import answer_notes

    rec = {"columns": ["a"], "rows": [[1]] * 100, "total_rows": 6000, "total_rows_exact": True}
    assert "The result has 6,000 rows (you see the first 10)" in answer_notes("SELECT a FROM t", rec)[0]
    assert "more than 100,000 rows" in answer_notes("SELECT a FROM t", {**rec, "total_rows": 100_000,
                                                                       "total_rows_exact": False})[0]
    assert "empty (0 rows)" in answer_notes("SELECT a FROM t", {**rec, "rows": [], "total_rows": 0})[0]
    assert answer_notes("SELECT a FROM t LIMIT 10", {**rec, "rows": [[1]] * 3, "total_rows": 3}) == []


def test_notes_reach_the_reviewer():
    executed = [{"submitted_sql": "SELECT a FROM t ORDER BY b DESC LIMIT 1", "executed_sql": "x", "columns": ["a"],
                 "rows": [[1]], "total_rows": 1, "total_rows_exact": True}]
    text = review_request([QUESTION], "SELECT a FROM t ORDER BY b DESC LIMIT 1", [], executed)
    assert "## Notes on this answer" in text and "LIMIT 1" in text


@pytest.mark.asyncio
async def test_each_agents_generations_link_its_own_langfuse_prompt(scripted_model):
    """Through the real Langfuse CallbackHandler (exported to memory): the reviewer runs inside the main agent's run,
    yet its generation must link the validator prompt and the main agent's generations the system prompt."""
    from langfuse import Langfuse
    from langfuse.langchain import CallbackHandler
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from deep_agent import observability
    from deep_agent.prompts.registry import LoadedPrompt

    exporter = InMemorySpanExporter()
    langfuse = Langfuse(public_key="pk-lf-unit-test-prompt-links", secret_key="sk-lf-unit-test-prompt-links", host="http://127.0.0.1:9",
                        span_exporter=exporter, flush_at=1, flush_interval=0.01)
    served = {key: LoadedPrompt(key, f"{key} prompt", "langfuse", 1,
                                SimpleNamespace(name=f"text2sql/deep_agent/{key}", version=1, is_fallback=False))
              for key in ("system", "validator")}
    main = scripted_model(_execute(), _review(), _submit())
    with patch("deep_agent.agent.load_prompt", lambda key: served[key]), \
         patch("deep_agent.validator.reviewer.load_prompt", lambda key: served[key]):
        agent = create_deep_agent(model=main, semantic_validation="always", validator_model=scripted_model(_verdict("pass")))
    with patch.object(observability, "_langfuse_handler", return_value=CallbackHandler(public_key="pk-lf-unit-test-prompt-links")), \
         _fake_trino():
        await agent.ainvoke({"messages": [("user", QUESTION)]}, observability.build_run_config("links", tracing=True))
    langfuse.flush()

    spans = exporter.get_finished_spans()
    by_id = {s.context.span_id: s for s in spans}

    def in_reviewer(span):  # is this span inside the reviewer subagent's run?
        while span is not None:
            if span.name == "semantic-validator":
                return True
            span = by_id.get(span.parent.span_id) if span.parent else None
        return False

    generations = [s for s in spans if s.attributes.get("langfuse.observation.type") == "generation"]
    owner_and_prompt = [("reviewer" if in_reviewer(g) else "main", g.attributes.get("langfuse.observation.prompt.name"))
                        for g in generations]
    assert owner_and_prompt.count(("reviewer", "text2sql/deep_agent/validator")) == 1   # the reviewer's one call
    assert owner_and_prompt.count(("main", "text2sql/deep_agent/system")) == 3          # execute, review, submit
    assert len(owner_and_prompt) == 4                                                   # and nothing linked wrongly


# ── run modes (deep_agent.run_mode) ──────────────────────────────────────────

@pytest.mark.parametrize("mode, explicit, expected", [
    ("serving", None, "always"), ("training", None, "on_demand"),
    ("serving", "off", "off"), ("training", "off", "off"), ("training", "always", "always"),
])
def test_reviewer_setting_follows_the_mode_unless_set(mode, explicit, expected):
    from deep_agent.run_mode import validation_for

    assert validation_for(mode, explicit) == expected


@pytest.mark.asyncio
async def test_training_offers_the_reviewer_on_demand_by_default(scripted_model, monkeypatch):
    from agent.config import settings

    monkeypatch.setattr(settings, "DEEP_AGENT_SEMANTIC_VALIDATION", None)  # by mode
    serving_reviewer = scripted_model(_verdict("pass"))
    serving = await _run(scripted_model(_execute(), _submit()), serving_reviewer, mode=None, thread="s")
    training_reviewer = scripted_model()
    training = await _run(scripted_model(_execute(), _submit()), training_reviewer, mode=None, run_mode="training",
                          thread="t")
    assert _submit_results(serving) == [ANSWER_RECEIVED] and len(serving_reviewer.seen) == 1  # serving: reviewed on submit
    assert len(training_reviewer.seen) == 0
    assert _submit_results(training) == [ANSWER_RECEIVED]       # training: the model may skip it


@pytest.mark.asyncio
async def test_submit_requires_a_run_in_training_too(scripted_model):
    state = await _run(scripted_model(_submit(), _execute(), _submit(call_id="s2")), mode="off", run_mode="training")
    assert _refused_then_accepted(_submit_results(state), NO_RUN_YET)  # feedback, then accepted
    assert state["final_result"]["status"] == "matched"


@pytest.mark.asyncio
async def test_serving_and_training_show_the_model_the_same_prompt_and_tools(scripted_model, monkeypatch):
    """The same prompt and tools, apart from the review instructions: serving reviews on submit, training doesn't."""
    from agent.config import settings
    from deep_agent.validator.modes import (
        ON_DEMAND_REVIEW_PROMPT,
        ON_DEMAND_VALIDATOR_DESCRIPTION,
        REVIEW_PROMPT,
        VALIDATOR_DESCRIPTION,
    )

    def without_review_instructions(value):
        if isinstance(value, str):
            for text in (REVIEW_PROMPT, ON_DEMAND_REVIEW_PROMPT, VALIDATOR_DESCRIPTION, ON_DEMAND_VALIDATOR_DESCRIPTION):
                value = value.replace(text, "<review instructions>")
            return value
        if isinstance(value, dict):
            return {k: without_review_instructions(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [without_review_instructions(v) for v in value]
        return value

    monkeypatch.setattr(settings, "DEEP_AGENT_SEMANTIC_VALIDATION", None)  # each mode's default reviewer setting
    worlds = {}
    for run_mode in ("serving", "training"):
        main = scripted_model(_execute(), _review(), _submit())
        await _run(main, scripted_model(_verdict("pass")), mode=None, run_mode=run_mode, thread=run_mode)
        worlds[run_mode] = (system_text(main.seen[0]), main.bound_tools[0])
    assert worlds["serving"] != worlds["training"]  # the review instructions differ ...
    assert without_review_instructions(worlds["serving"]) == without_review_instructions(worlds["training"])  # ... only


@pytest.mark.asyncio
async def test_training_ends_with_no_answer_after_the_model_call_bound(scripted_model):
    main = scripted_model(*[_execute(call_id=f"e{i}") for i in range(10)])
    state = await _run(main, mode="off", run_mode="training", max_model_calls=3)
    assert len(main.seen) == 3
    assert state["final_result"]["status"] == "no_answer"


def test_training_runs_are_tagged():
    from deep_agent.observability import build_run_config

    assert build_run_config("t", mode="training", tracing=False)["metadata"]["langfuse_tags"] == ["deep-agent", "training"]
    assert build_run_config("t", mode="serving", tracing=False)["metadata"]["langfuse_tags"] == ["deep-agent"]



@pytest.mark.asyncio
async def test_training_bounds_a_delegated_subagent_too(policy_model):
    """A general-purpose subagent that keeps calling tools stops at the model-call bound in training mode."""
    sub_calls = []

    def policy(messages):
        if any(m.type == "human" and "explore" in m.text for m in messages):              # inside the subagent
            sub_calls.append(1)
            return _execute(call_id=f"sub{len(sub_calls)}")
        if not any(m.type == "tool" and m.name == "task" for m in messages):              # main agent: delegate once
            return _call("task", {"description": "explore the orders table", "subagent_type": "general-purpose"}, "t1")
        return AIMessage("done")

    agent = create_deep_agent(model=policy_model(policy), mode="training", semantic_validation="off", max_model_calls=3)
    with _fake_trino():
        await agent.ainvoke({"messages": [("user", QUESTION)]}, {"configurable": {"thread_id": "bound-sub"}})
    assert len(sub_calls) == 3


@pytest.mark.asyncio
async def test_on_demand_records_a_dispute_of_a_failed_review(scripted_model):
    main = scripted_model(_execute(), _review(), _submit(validation_response="הספירה נכונה: כל שורה היא הזמנה"))
    state = await _run(main, scripted_model(_verdict("fail", [ISSUE])), mode="on_demand")
    assert _submit_results(state) == [ANSWER_RECEIVED]          # on demand: accepted
    review = state["final_result"]["semantic_validation"]
    assert review["verdict"] == "disputed" and review["response"].startswith("הספירה נכונה")


# ── a SQL that differs from the executed one only in its LIMIT ───────────────

def _record(executed_sql, total, exact=True):
    return {"submitted_sql": executed_sql, "executed_sql": executed_sql, "columns": ["n"], "rows": [[1]] * min(total, 100),
            "total_rows": total, "total_rows_exact": exact}


@pytest.mark.parametrize("ran, total, submitted, same", [
    ("SELECT a FROM t LIMIT 10", 3, "SELECT a FROM t", True),               # the LIMIT cut nothing
    ("SELECT a FROM t LIMIT 10", 3, "select a from t limit 50;", True),
    ("SELECT a FROM t", 40, "SELECT a FROM t LIMIT 100", True),             # the new LIMIT keeps every row
    ("SELECT a FROM t ORDER BY a FETCH FIRST 10 ROWS ONLY", 3, "SELECT a FROM t ORDER BY a", True),
    ("SELECT a FROM t LIMIT 10", 10, "SELECT a FROM t", False),             # 10 of 10: maybe cut
    ("SELECT a FROM t", 6000, "SELECT a FROM t LIMIT 100", False),          # the new LIMIT drops rows
    ("SELECT a FROM t LIMIT 10", 3, "SELECT a FROM t LIMIT 2", False),
    ("SELECT a FROM t LIMIT 10", 3, "SELECT a FROM t LIMIT 10 OFFSET 1", False),  # OFFSET is part of the query
    ("SELECT a FROM t ORDER BY a FETCH FIRST 3 ROWS WITH TIES", 2, "SELECT a FROM t ORDER BY a", False),
    ("SELECT a FROM t ORDER BY a FETCH FIRST ROWS ONLY", 1, "SELECT a FROM t ORDER BY a", False),  # 1 row: maybe cut
    ("SELECT a FROM t ORDER BY a FETCH NEXT ROWS ONLY", 1, "SELECT a FROM t ORDER BY a", False),
    ("WITH x AS (SELECT a FROM t LIMIT 5) SELECT a FROM x", 5, "WITH x AS (SELECT a FROM t) SELECT a FROM x", False),
    ("SELECT a FROM t LIMIT 10", 3, "SELECT b FROM t", False),
])
def test_answers_with_accepts_only_a_limit_that_provably_changes_nothing(ran, total, submitted, same):
    from deep_agent.answer.verification import answers_with

    assert answers_with(submitted, _record(ran, total)) is same


def test_a_count_that_stopped_proves_nothing():
    from deep_agent.answer.verification import answers_with

    assert not answers_with("SELECT a FROM t LIMIT 200000", _record("SELECT a FROM t", 100_000, exact=False))
    assert answers_with("SELECT a FROM t", _record("SELECT a FROM t", 100_000, exact=False))  # the same SQL


@pytest.mark.asyncio
async def test_a_review_without_a_limit_that_cut_nothing_applies_to_the_run(scripted_model):
    """Ran with LIMIT 10 (1 row came back), had the SQL reviewed without the LIMIT: same rows, so that review counts
    for the run — submitting it is accepted without another review."""
    reviewer = scripted_model(_verdict("pass"))
    main = scripted_model(_execute(f"{SQL} LIMIT 10"), _review(SQL), _submit(f"{SQL} LIMIT 10"))
    state = await _run(main, reviewer)
    assert _submit_results(state) == [ANSWER_RECEIVED] and len(reviewer.seen) == 1
    final = state["final_result"]
    assert final["status"] == "matched" and final["result"]["rows"] == [[42]]
    assert final["semantic_validation"]["verdict"] == "passed" and final["semantic_validation"]["reviewed_final_sql"]


@pytest.mark.asyncio
async def test_a_limit_that_cut_rows_needs_the_sql_run_as_submitted(scripted_model):
    """Only LIMIT 10 ran (maybe cut): submitting the SQL without it names no run and is refused with the turn's
    runs; the agent runs it as written, has it reviewed, and the user gets that run's rows."""
    def trino(sql, keep_rows, count_sql=None, count_limit=None, count_timeout_s=None, reuse_connection=False):
        n = 10 if sql.endswith("LIMIT 10") else 40
        return TrinoExecutionResult(success=True, rows=[[i] for i in range(n)], columns=["n"], row_count=n,
                                    total_rows=n, query_id=f"q{next(_ids)}")

    main = scripted_model(_execute(f"{SQL} LIMIT 10"), _review(f"{SQL} LIMIT 10"), _submit(SQL),
                          _execute(SQL, call_id="e2"), _review(SQL, call_id="r2"), _submit(SQL, call_id="s2"))
    reviewer = scripted_model(_verdict("pass"), _verdict("pass", call_id="v2"))
    agent = create_deep_agent(model=main, semantic_validation="always", validator_model=reviewer)
    with patch.object(query_result, "execute_query_counted", side_effect=trino):
        state = await agent.ainvoke({"messages": [("user", QUESTION)]}, {"configurable": {"thread_id": "lim"}})
    results = _submit_results(state)
    assert _refused_then_accepted(results, UNKNOWN_RUN) and execution_id(f"{SQL} LIMIT 10") in results[0]
    final = state["final_result"]
    assert final["status"] == "matched" and final["result"]["total_rows"] == 40


# ── submit_answer must come alone ────────────────────────────────────────────

def _together(*calls):
    """One model message with several tool calls."""
    return AIMessage("", tool_calls=[c.tool_calls[0] for c in calls])


def _unanswered(state):
    answered = {m.tool_call_id for m in state["messages"] if m.type == "tool"}
    return [c["id"] for m in state["messages"] if m.type == "ai" for c in m.tool_calls if c["id"] not in answered]


@pytest.mark.asyncio
async def test_execute_sent_with_submit_is_not_dropped(scripted_model):
    """The SQL hasn't run: the submit is refused, the execute is answered 'not run' (not silently dropped), and
    the agent runs it on its own, has it reviewed and submits."""
    main = scripted_model(_together(_execute(), _submit()), _execute(call_id="e2"), _review(),
                          _submit(call_id="s2"))
    calls = []

    def trino(*args, **kwargs):
        calls.append(args[0])
        return _trino()

    agent = create_deep_agent(model=main, semantic_validation="always", validator_model=scripted_model(_verdict("pass")))
    with patch.object(query_result, "execute_query_counted", side_effect=trino):
        state = await agent.ainvoke({"messages": [("user", QUESTION)]}, {"configurable": {"thread_id": "solo1"}})
    assert _refused_then_accepted(_submit_results(state), NO_RUN_YET)
    skipped = [m.text for m in state["messages"] if m.type == "tool" and m.tool_call_id == "e1"]
    assert skipped == [SKIPPED_WITH_SUBMIT]
    assert len(calls) == 1                                   # only the execute that came on its own ran
    assert state["final_result"]["status"] == "matched" and _unanswered(state) == []


@pytest.mark.asyncio
async def test_review_sent_with_submit_is_not_run_and_the_submit_is_reviewed(scripted_model):
    reviewer = scripted_model(_verdict("pass"))
    main = scripted_model(_execute(), _together(_review(), _submit()))
    state = await _run(main, reviewer)
    assert _submit_results(state) == [ANSWER_RECEIVED]
    assert len(reviewer.seen) == 1                           # only the review on submit ran, not the `task` call
    assert state["final_result"]["semantic_validation"]["verdict"] == "passed" and _unanswered(state) == []


@pytest.mark.asyncio
async def test_an_accepted_submit_ends_the_run_without_running_the_other_calls(scripted_model):
    """Already run and approved: the answer is accepted and the extra review is skipped (no wasted reviewer run)."""
    reviewer = scripted_model(_verdict("pass"))
    main = scripted_model(_execute(), _review(), _together(_review(call_id="r2"), _submit()))
    state = await _run(main, reviewer)
    assert _submit_results(state) == [ANSWER_RECEIVED]
    assert len(reviewer.seen) == 1
    skipped = [m.text for m in state["messages"] if m.type == "tool" and m.tool_call_id == "r2"]
    assert skipped == [SKIPPED_ANSWERED]
    assert state["final_result"]["status"] == "matched" and _unanswered(state) == []


# ── reminders: one per stretch of work ───────────────────────────────────────

def _reminders(state):
    from deep_agent.context import REMINDER_NAME
    return sum(1 for m in state["messages"] if getattr(m, "name", None) == REMINDER_NAME)


@pytest.mark.asyncio
async def test_an_answer_written_as_text_again_after_a_failed_review_gets_another_reminder(scripted_model):
    """prose → reminder → submit (reviewed on submit: fail) → prose again. The review is real work since the first
    reminder, so a second reminder rescues the run; the agent disputes and its answer is accepted."""
    main = scripted_model(_execute(), AIMessage("התשובה: 42 הזמנות"), _submit(), AIMessage("התשובה: 42 הזמנות"),
                          _submit(call_id="s2", validation_response="הספירה נכונה"))
    state = await _run(main, scripted_model(_verdict("fail", [ISSUE])))
    assert _submit_results(state)[-1] == ANSWER_RECEIVED
    assert _reminders(state) == 2
    assert state["final_result"]["status"] == "matched"
    assert state["final_result"]["semantic_validation"]["verdict"] == "disputed"


@pytest.mark.asyncio
async def test_no_second_reminder_without_work_in_between(scripted_model):
    """A refused submit isn't progress: prose → reminder → refused submit → prose ends without a loop."""
    main = scripted_model(AIMessage("התשובה: 42"), _submit(), AIMessage("התשובה: 42"))
    state = await _run(main, scripted_model())
    results = _submit_results(state)
    assert len(results) == 1 and results[0].startswith(NO_RUN_YET)
    assert _reminders(state) == 1
    assert state["final_result"]["status"] == "no_answer"


# ── serving vs training for this round's changes ─────────────────────────────

@pytest.mark.asyncio
async def test_progress_reminders_are_serving_only(scripted_model):
    """Serving rescues an answer written as text, again after real work; training observes and never reminds."""
    script = lambda: scripted_model(AIMessage("טיוטה"), _execute(), AIMessage("התשובה: 42"), _submit())  # noqa: E731
    serving = await _run(script(), mode="off", run_mode="serving", thread="srv")
    main = script()
    training = await _run(main, mode="off", run_mode="training", thread="trn")
    assert _reminders(serving) == 2 and serving["final_result"]["status"] == "matched"
    assert _reminders(training) == 0 and training["final_result"]["status"] == "no_answer"
    assert len(main.seen) == 1                                   # the text ended the training run
    assert training["final_result"]["model_note"] == "טיוטה"     # reported the same way in both modes


@pytest.mark.asyncio
@pytest.mark.parametrize("run_mode", ["serving", "training"])
async def test_submit_alone_and_submit_by_run_are_the_same_in_both_modes(scripted_model, run_mode):
    """Environment rules, not rescue: a submit sent with another call is refused (its run hasn't happened) and the
    call answered 'not run'; then the run, submitted by its execution_id, is accepted — in serving and training."""
    main = scripted_model(_together(_execute(f"{SQL} LIMIT 10"), _submit(f"{SQL} LIMIT 10")),
                          _execute(f"{SQL} LIMIT 10", call_id="e2"), _submit(f"{SQL} LIMIT 10", call_id="s2"))
    state = await _run(main, mode="off", run_mode=run_mode, thread=run_mode)
    assert _refused_then_accepted(_submit_results(state), NO_RUN_YET)
    assert [m.text for m in state["messages"] if m.type == "tool" and m.tool_call_id == "e1"] == [SKIPPED_WITH_SUBMIT]
    assert state["final_result"]["status"] == "matched" and _unanswered(state) == []


@pytest.mark.asyncio
async def test_calls_answered_not_run_are_not_work_for_another_reminder(scripted_model):
    """After a reminder, a refused submit sent with another call (answered "not run") is no progress: prose
    then ends the run instead of earning another reminder (no reminder loop)."""
    main = scripted_model(AIMessage("התשובה: 42"), _together(_execute(), _submit()), AIMessage("התשובה: 42"))
    state = await _run(main, scripted_model(), mode="off", thread="noloop")
    results = _submit_results(state)
    assert len(results) == 1 and results[0].startswith(NO_RUN_YET)
    assert _reminders(state) == 1 and state["final_result"]["status"] == "no_answer"


def test_a_non_integer_limit_is_not_comparable():
    from deep_agent.answer.verification import answers_with, split_limit

    assert split_limit("SELECT a FROM t LIMIT 1.5")[0] is None
    assert not answers_with("SELECT a FROM t LIMIT 1.5", _record("SELECT a FROM t", 3))


@pytest.mark.asyncio
async def test_the_answer_shows_the_sql_exactly_as_it_ran(scripted_model):
    """The submitted run's SQL is shown as it ran (never a retyped copy); a review of it with a LIMIT that cuts
    nothing still counts as its review."""
    main = scripted_model(_execute(SQL), _review(f"{SQL} LIMIT 50"), _submit(SQL))
    state = await _run(main, scripted_model(_verdict("pass")))
    assert state["final_result"]["status"] == "matched" and state["final_result"]["sql"] == SQL
