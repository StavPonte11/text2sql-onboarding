"""
Serving the Deep Agent behind the existing `chat_with_agent` MCP tool.

- One agent per process (built lazily, shared by all requests); per-request data travels in
  DeepAgentContext (connection, user) and the thread id.
- Durable threads: AsyncPostgresSaver when DEEP_AGENT_CHECKPOINT_DB_URL is set (shared by all
  replicas, survives restarts), otherwise an in-memory saver.
- Streaming: the same Redis events the legacy graph publishes (`agent_stream:{thread_id}`,
  {"thread_id", "node", "status"}), so the backend SSE relay and UI work unchanged. Nodes are
  named `deep:<tool>` (e.g. deep:execute_trino_query), `deep:review:<tool>` for the independent
  reviewer's tools (deep_agent.validator), plus `deep:answer`. A call to a subagent (the `task`
  tool) is named by the subagent: `deep:reviewer` for the semantic-validator, else
  `deep:subagent`. The returned execution_path ends with `deep:answer` when the run gave an answer.
- Response: the legacy JSON contract (status / summary / sql_query / sql_explanation /
  interrupt_details / trace_id / execution_path / is_unanswerable) plus
  `verification`, `executed`, `recovered_from_text`, `semantic_validation` and `confidence`.
- Run limit: none by default. A caller that stops waiting after N seconds passes `timeout_s`;
  the run is then cancelled at that point (no tokens spent on an answer nobody receives).
- Clarification (only with DEEP_AGENT_CLARIFICATIONS_ENABLED): an answer with needs_clarification returns status "interrupted" with
  interrupt_details {"type": "hitl_escalation", "subtype": "clarification", "reason": <question>},
  which the UI already renders as a free-text prompt. The reply (resume_value) is sent as the
  next user message on the same thread.
"""

import ast
import asyncio
import json
import logging
import time
from typing import Any
from uuid import UUID

from langchain_core.callbacks import AsyncCallbackHandler
from langgraph.checkpoint.memory import MemorySaver

from agent.config import settings
from agent.llm import get_llm
from agent.utils.redis_publisher import publish_node_event
from deep_agent import observability
from deep_agent.agent import create_deep_agent
from agent.utils.failures import run_failure
from agent.row_security import UNAVAILABLE, CatalogRefused, denied_message, notice
from deep_agent.answer.render import render_markdown
from deep_agent.context import DeepAgentContext, current_turn
from deep_agent.prompts.registry import PROMPT_KEYS, load_prompt
from deep_agent.validator.reviewer import VALIDATOR_NAME

logger = logging.getLogger(__name__)

# model (None = the configured default) -> (agent, the prompt texts it was built with)
_agents: dict[str | None, tuple[Any, tuple[str, ...] | None]] = {}
_agent_lock: asyncio.Lock | None = None
_checkpointer = None
_pg_pool = None

UNANSWERED = {"no_answer", "not_executed"}


async def build_checkpointer():
    """AsyncPostgresSaver over a process-wide pool when configured, else MemorySaver."""
    global _pg_pool
    if not settings.DEEP_AGENT_CHECKPOINT_DB_URL:
        logger.warning("DEEP_AGENT_CHECKPOINT_DB_URL not set — deep-agent threads are in-memory (lost on restart)")
        return MemorySaver()
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool

    _pg_pool = AsyncConnectionPool(
        settings.DEEP_AGENT_CHECKPOINT_DB_URL, open=False, max_size=10,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
    )
    await _pg_pool.open()
    saver = AsyncPostgresSaver(_pg_pool)
    await saver.setup()  # idempotent: creates/migrates the checkpoint tables
    return saver


def _current_prompts() -> tuple[str, ...]:
    """The prompt texts an agent is built from (Langfuse when enabled — SDK-cached — else the packaged .md)."""
    return tuple(load_prompt(key).text for key in PROMPT_KEYS)


async def get_deep_agent(model: str | None = None):
    """The process-wide Deep Agent for `model` (None = the configured default), rebuilt when a prompt changed.

    One agent per model: the chosen model is both the agent and its reviewer. Prompts are checked per request,
    so a run keeps the prompt it started with and the next request gets the new one.
    """
    global _agent_lock, _checkpointer
    if model == settings.LLM_MODEL:
        model = None  # the default model by name is the default agent — one cached agent, not two
    prompts = await asyncio.to_thread(_current_prompts)
    cached = _agents.get(model)
    if cached is not None and cached[1] == prompts:
        return cached[0]
    if _agent_lock is None:
        _agent_lock = asyncio.Lock()
    async with _agent_lock:
        cached = _agents.get(model)
        if cached is None or cached[1] != prompts:
            if _checkpointer is None:
                _checkpointer = await build_checkpointer()
            if cached is not None:
                logger.info("Deep agent prompts changed — rebuilding the agent (model=%s)", model or "default")
            if model is None:
                agent = create_deep_agent(checkpointer=_checkpointer)
            else:
                llm = get_llm(model=model)
                agent = create_deep_agent(checkpointer=_checkpointer, model=llm, validator_model=llm)
            _agents[model] = (agent, prompts)
    return _agents[model][0]


def reset_for_tests(agent=None) -> None:
    global _agent_lock, _checkpointer
    _agents.clear()
    _agent_lock, _checkpointer = None, None
    if agent is not None:
        _agents[None] = (agent, _current_prompts())


def _tool_input(input_str: str | None, inputs: Any) -> dict[str, Any]:
    """The tool call's arguments: LangChain passes them as `inputs`, and as a string in input_str."""
    if isinstance(inputs, dict):
        return inputs
    for parse in (json.loads, ast.literal_eval):
        try:
            parsed = parse(input_str or "")
        except (ValueError, SyntaxError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return {}


class StreamPublisher(AsyncCallbackHandler):
    """Publishes tool start/end to the legacy Redis stream and records the execution path."""

    def __init__(self, thread_id: str) -> None:
        self.thread_id = thread_id
        self.execution_path: list[str] = []
        self._names: dict[UUID, str] = {}

    async def _publish(self, node: str, status: str) -> None:
        await publish_node_event(self.thread_id, node, status)

    async def on_tool_start(self, serialized, input_str, *, run_id, tags=None, **kwargs) -> None:
        tool = (serialized or {}).get("name") or kwargs.get("name") or "tool"
        if VALIDATOR_NAME in (tags or []):
            name = f"deep:review:{tool}"
        elif tool == "task":  # deepagents' subagent tool: name the step by the subagent it calls
            subagent = _tool_input(input_str, kwargs.get("inputs")).get("subagent_type")
            name = "deep:reviewer" if subagent == VALIDATOR_NAME else "deep:subagent"
        else:
            name = f"deep:{tool}"
        self._names[run_id] = name
        self.execution_path.append(name)
        await self._publish(name, "active")

    async def on_tool_end(self, output, *, run_id, **kwargs) -> None:
        await self._publish(self._names.pop(run_id, "deep:tool"), "completed")

    async def on_tool_error(self, error, *, run_id, **kwargs) -> None:
        await self._publish(self._names.pop(run_id, "deep:tool"), "error")


def to_response(thread_id: str, final_result: dict[str, Any], trace_id: str | None,
                execution_path: list[str]) -> dict[str, Any]:
    answer = final_result.get("answer") or {}
    status = final_result.get("status", "no_answer")
    base = {
        "thread_id": thread_id,
        "verification": status,
        "executed": bool(final_result.get("executed")),
        "recovered_from_text": bool(final_result.get("recovered_from_text")),
        "semantic_validation": final_result.get("semantic_validation"),
        "confidence": answer.get("confidence"),
        "trace_id": trace_id,
        "execution_path": execution_path,
    }
    if status == "clarification":
        return {
            **base,
            "status": "interrupted",
            "interrupt_details": {
                "type": "hitl_escalation",
                "subtype": "clarification",
                "reason": answer.get("needs_clarification") or answer.get("explanation_he") or "",
            },
            "sql_query": None,
        }
    return {
        **base,
        "status": "completed",
        "summary": render_markdown({**final_result, "sql": None}),  # SQL is returned separately
        "raw_data_ref": None,
        "sql_query": final_result.get("sql"),
        "sql_explanation": answer.get("explanation_he"),
        "result": final_result.get("result"),  # up to RESULT_MAX_ROWS rows + total_rows (agent.utils.query_result)
        # A run that raised isn't "unanswerable": `error` says why (callers retry e.g. a rate limit)
        "is_unanswerable": status in UNANSWERED and not final_result.get("failed"),
        **({"error": final_result.get("error")} if final_result.get("failed") else {}),
    }


def _resume_text(resume_value: str | dict | None) -> str | None:
    if isinstance(resume_value, str):
        return resume_value
    if isinstance(resume_value, dict):
        return resume_value.get("feedback") or resume_value.get("answer")
    return None


async def run_deep_chat(
    *,
    connection_id: int | None,
    query: str | None = None,
    thread_id: str,
    resume_value: str | dict | None = None,
    user_id: str | None = None,
    timeout_s: float | None = None,
    model: str | None = None,
    agent=None,
) -> dict[str, Any]:
    """One chat turn on the Deep Agent, in the legacy chat_with_agent response shape.

    timeout_s: how long the caller will wait. The run is cancelled when it expires; None = no limit.
    model: a model LLM_BASE_URL serves (agent and reviewer); None = the configured default.
    """
    message = query if resume_value is None else _resume_text(resume_value)
    if not message:
        return {"error": "Query is required for new chat session." if resume_value is None
                else "resume_value must be the user's answer (a string or {'feedback': ...})."}

    agent = agent or await get_deep_agent(model)
    if resume_value is not None:
        existing = await agent.aget_state({"configurable": {"thread_id": thread_id}})
        if not existing.values:  # an answer to a question this agent never asked
            return {"error": f"Thread ID '{thread_id}' not found or has no active session."}
    context = DeepAgentContext(connection_id=connection_id, user_id=user_id)
    publisher = StreamPublisher(thread_id)
    config = observability.build_run_config(thread_id, user_id=user_id, connection_id=connection_id,
                                            callbacks=[publisher])
    start = time.perf_counter()
    try:
        async with asyncio.timeout(timeout_s):  # None = no limit
            state = await agent.ainvoke({"messages": [("user", message)]}, config, context=context)
        final_result = state.get("final_result") or {"status": "no_answer", "executed": False}
    except TimeoutError:
        logger.warning("deep agent run %s cancelled: the caller waits only %ss", thread_id, timeout_s)
        state = (await agent.aget_state(config)).values
        final_result = {"status": "no_answer", "executed": False,
                        "error": f"stopped after {timeout_s:g}s: the caller does not wait longer"}
    except CatalogRefused:  # permissions can't be checked: nothing was run, and the user is told so in plain words
        logger.warning("deep agent run %s: the catalog is withheld by row security", thread_id)
        state = {"access_denied": UNAVAILABLE}
        final_result = {"status": "no_answer", "executed": False, "model_note": denied_message(UNAVAILABLE)}
    except Exception as exc:  # e.g. the model server answered 500: a reply that says so, not an error page
        logger.exception("deep agent run %s failed", thread_id)
        try:
            state = (await agent.aget_state(config)).values
        except Exception:  # the checkpointer may be what failed: report the original error anyway
            state = {}
        final_result = {"status": "no_answer", "executed": False, "error": run_failure(exc), "failed": True}

    await publish_node_event(thread_id, "deep:answer", "completed")
    execution_path = list(publisher.execution_path)
    if final_result.get("status", "no_answer") not in ("no_answer", "clarification"):
        execution_path.append("deep:answer")  # the answer step the stream showed, when there is one
    trace_id = observability.langfuse_trace_id(config)
    observability.score_run(trace_id, observability.run_metrics(current_turn(state.get("messages") or []),
                                                               time.perf_counter() - start, final_result))
    observability.flush()
    response = to_response(thread_id, final_result, trace_id, execution_path)
    refused_for_good = bool(state.get("access_denied"))  # the run's message already says it: no second notice
    if (permissions_note := notice()) and response.get("summary") and not refused_for_good:  # added by code, whatever the model wrote
        response["summary"] = f"{response['summary']}\n\n{permissions_note}"
    return response
