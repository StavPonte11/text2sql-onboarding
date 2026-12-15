import json
from unittest.mock import patch

import pytest
from core.trino import TrinoExecutionResult
from langchain_core.messages import AIMessage

from agent.utils import query_result
from deep_agent.agent import create_deep_agent
from deep_agent.answer.render import render_markdown
from deep_agent.answer.schema import SubmitAnswer, answer_schema
from deep_agent.answer.verification import execution_id, normalize_sql, verify_answer
from tests.deep_agent.conftest import system_text
from tests.trino_fakes import counted

EXECUTED = "SELECT COUNT(DISTINCT flight_id) AS flights FROM \"postgres\".\"public\".\"flights_table\" WHERE launch_country = 'France'"
# The model submits the run by its execution_id (from the run's result); it never retypes the SQL.
EXEC_ID = execution_id(EXECUTED)


def _trino(rows):
    return TrinoExecutionResult(success=True, rows=rows, columns=["flights"], row_count=len(rows), query_id="q-1")


def _policy(final_args, content=""):
    def policy(messages):
        tool_msgs = [m for m in messages if m.type == "tool"]
        if not tool_msgs:
            return AIMessage("", tool_calls=[{"name": "execute_trino_query", "args": {"sql": EXECUTED}, "id": "e1"}])
        return AIMessage(content, tool_calls=[{"name": "submit_answer", "args": final_args, "id": "final"}])
    return policy


ANSWER = {"execution_id": EXEC_ID, "explanation_he": "סופרת טיסות ייחודיות שהמריאו מצרפת", "assumptions": ["טיסה = flight_id"],
          "confidence": "high"}


async def _run(policy_model, policy, tool_results, clarifications=False):
    agent = create_deep_agent(model=policy_model(policy), clarifications_enabled=clarifications)
    with patch.object(query_result, "execute_query_counted", side_effect=counted(*tool_results)) as trino:
        result = await agent.ainvoke({"messages": [("user", "כמה טיסות המריאו מצרפת")]},
                                     {"configurable": {"thread_id": "a"}})
    return result, trino


@pytest.mark.asyncio
async def test_answer_is_bound_to_the_executed_query(policy_model):
    result, trino = await _run(policy_model, _policy(ANSWER), [_trino([[466]])])

    final = result["final_result"]
    assert final["status"] == "matched" and final["executed"] is True
    assert final["sql"] == EXECUTED and final["execution_id"] == EXEC_ID   # the run's SQL exactly as it ran
    assert final["result"]["rows"] == [[466]]           # rows from Trino, not model text
    assert final["answer"]["confidence"] == "high"
    assert trino.call_count == 1                        # the final SQL is not run again
    assert len(result["executed_queries"]) == 1


def test_a_run_that_never_happened_is_never_executed_or_shown():
    """submit_answer refuses an unknown execution_id (SubmitApprovalMiddleware); if it ever reached verification,
    nothing runs and no SQL is shown."""
    answer = SubmitAnswer(execution_id="ex_000000", explanation_he="הסבר", confidence="high")
    with patch.object(query_result, "execute_query_counted") as run:
        final = verify_answer(answer, [])
    run.assert_not_called()
    assert final["status"] == "not_executed" and final["executed"] is False and final["result"] is None
    assert final["sql"] is None


@pytest.mark.asyncio
async def test_clarification_path_when_enabled(policy_model):
    ask = {"execution_id": None, "explanation_he": "", "confidence": "low", "needs_clarification": "האם הכוונה לנחיתות או להמראות?"}
    result, _ = await _run(policy_model, _policy(ask), [_trino([[466]])], clarifications=True)

    final = result["final_result"]
    assert final["status"] == "clarification"
    assert render_markdown(final) == "האם הכוונה לנחיתות או להמראות?"


@pytest.mark.asyncio
async def test_list_content_from_reasoning_models_is_fine(policy_model):
    reasoning = [{"type": "reasoning", "reasoning": "thinking..."}, {"type": "text", "text": "submitting"}]
    result, _ = await _run(policy_model, _policy(ANSWER, content=reasoning), [_trino([[466]])])
    assert result["final_result"]["status"] == "matched"


def test_render_markdown_builds_table_from_rows():
    final = {
        "status": "matched", "executed": True, "sql": "SELECT a, b FROM t",
        "answer": {"explanation_he": "הסבר", "assumptions": ["הנחה"], "confidence": "high"},
        "result": {"columns": ["a", "b"], "rows": [["x|y", None], [1, "line\nbreak"]], "total_rows": 6000,
                   "total_rows_exact": True, "query_id": "q"},
    }
    md = render_markdown(final)
    assert "| a | b |" in md
    assert "| x\\|y |  |" in md and "| 1 | line break |" in md
    assert "**הנחות:**\n- הנחה" in md
    assert "_מוצגות 2 מתוך 6,000 שורות._" in md
    assert md.endswith("```sql\nSELECT a, b FROM t\n```")


def test_render_reports_failed_final_sql():
    final = {"status": "not_executed", "executed": False, "sql": "SELECT x FROM t", "result": None,
             "error": "Column 'x' cannot be resolved", "answer": {"explanation_he": "הסבר"}}
    assert "לא ניתן היה להריץ" in render_markdown(final)


def test_normalize_sql_equivalence():
    """Still used to match reviews to runs: whitespace, keyword case and a trailing semicolon don't matter."""
    restated = ("select count(distinct flight_id) as flights\nfrom \"postgres\".\"public\".\"flights_table\"\n"
                "where launch_country = 'France';")
    assert normalize_sql(EXECUTED) == normalize_sql(restated)
    assert normalize_sql("```sql\nSELECT 1;\n```") == normalize_sql("select 1")
    assert normalize_sql("SELECT 1") != normalize_sql("SELECT 2")
    assert normalize_sql("SELECT a -- pick a\nFROM t") == normalize_sql("SELECT /* other */ a FROM t")


def test_verify_without_structured_answer():
    assert verify_answer(None, [])["status"] == "no_answer"


def test_answer_schema_requires_explanation_and_confidence():
    with pytest.raises(ValueError):
        SubmitAnswer(execution_id="ex_1")


def test_clarifications_are_off_by_default():
    schema = answer_schema()
    assert schema.__name__ == "submit_answer"
    assert "needs_clarification" not in schema.model_fields
    assert schema.model_fields["execution_id"].is_required()  # the model must always commit to a run
    enabled = answer_schema(True)
    assert enabled.__name__ == "submit_answer"             # same tool name either way
    assert "needs_clarification" in enabled.model_fields and not enabled.model_fields["execution_id"].is_required()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_clarification_only_mentioned_in_prompt_when_enabled(scripted_model, enabled):
    model = scripted_model(AIMessage("", tool_calls=[{"name": "execute_trino_query", "args": {"sql": EXECUTED}, "id": "e"}]),
                           AIMessage("", tool_calls=[{"name": "submit_answer", "args": {**ANSWER}, "id": "f"}]))
    agent = create_deep_agent(model=model, clarifications_enabled=enabled)
    with patch.object(query_result, "execute_query_counted", return_value=_trino([[1]])):
        await agent.ainvoke({"messages": [("user", "q")]}, {"configurable": {"thread_id": f"c{enabled}"}})
    assert ("needs_clarification" in system_text(model.seen[0])) is enabled


@pytest.mark.asyncio
async def test_the_model_sees_context_rows_and_the_user_gets_result_rows(policy_model, monkeypatch):
    """One execution serves both: the model saw CONTEXT_MAX_ROWS rows and the total, the user gets RESULT_MAX_ROWS."""
    monkeypatch.setattr(query_result.settings, "CONTEXT_MAX_ROWS", 10)
    monkeypatch.setattr(query_result.settings, "RESULT_MAX_ROWS", 100)
    result, trino = await _run(policy_model, _policy(ANSWER), [_trino([[i] for i in range(6000)])])

    tool_message = next(m for m in result["messages"] if m.type == "tool" and m.name == "execute_trino_query")
    seen = json.loads(tool_message.text)["data"]
    assert len(seen["rows"]) == 10 and seen["total_rows"] == 6000
    final = result["final_result"]
    assert final["status"] == "matched" and len(final["result"]["rows"]) == 100
    assert (final["result"]["total_rows"], final["result"]["total_rows_exact"]) == (6000, True)
    assert trino.call_count == 1                        # the final SQL is not run again


# ── recovery of answers written as text (gpt-oss behind the configured server) ──

def _text_ending_policy(final_text):
    def policy(messages):
        if not [m for m in messages if m.type == "tool"]:
            return AIMessage("", tool_calls=[{"name": "execute_trino_query", "args": {"sql": EXECUTED}, "id": "e1"}])
        return AIMessage(final_text, response_metadata={"finish_reason": "tool_calls"})
    return policy


@pytest.mark.asyncio
@pytest.mark.parametrize("wrap", [lambda j: j, lambda j: f"```json\n{j}\n```"], ids=["bare", "fenced"])
async def test_answer_written_as_json_text_is_recovered(policy_model, wrap):
    import json as _json

    result, trino = await _run(policy_model, _text_ending_policy(wrap(_json.dumps(ANSWER, ensure_ascii=False))),
                                   [_trino([[466]])])
    final = result["final_result"]
    assert final["status"] == "matched" and final["executed"] is True
    assert final["result"]["rows"] == [[466]]
    assert final["recovered_from_text"] is True
    assert trino.call_count == 1                        # the final SQL is not run again


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "סיימתי, התשובה היא 466",                                  # prose, not an answer object
    '{"execution_id": "ex_1"}',                               # JSON, but missing required fields
    '{"explanation_he": "x", "confidence": "high"',           # broken JSON
], ids=["prose", "invalid-schema", "broken-json"])
async def test_text_that_is_not_a_valid_answer_is_not_recovered(policy_model, text):
    result, _ = await _run(policy_model, _text_ending_policy(text), [_trino([[466]])])
    final = result["final_result"]
    assert final["status"] == "no_answer" and final["executed"] is False
    assert final["recovered_from_text"] is False


@pytest.mark.asyncio
async def test_a_real_tool_call_is_not_marked_recovered(policy_model):
    result, _ = await _run(policy_model, _policy(ANSWER), [_trino([[466]])])
    assert result["final_result"]["recovered_from_text"] is False


def test_execution_id_is_required():
    with pytest.raises(ValueError):
        SubmitAnswer(execution_id="", explanation_he="x", confidence="low")


@pytest.mark.asyncio
async def test_without_an_answer_the_user_sees_why(scripted_model):
    """The model couldn't answer (e.g. every query failed) and said why in text: that reaches the user."""
    why = "לא ניתן היה להריץ שאילתות: מסד הנתונים לא זמין."
    model = scripted_model(AIMessage("טיוטה"), AIMessage(why))           # the second reply follows the reminder
    agent = create_deep_agent(model=model)
    result = await agent.ainvoke({"messages": [("user", "q")]}, {"configurable": {"thread_id": "why"}})
    final = result["final_result"]
    assert final["status"] == "no_answer" and final["model_note"] == why
    assert render_markdown(final).endswith(f"**הסבר הסוכן:**\n{why}")
