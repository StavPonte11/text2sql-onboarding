import asyncio
import functools
import json
import logging
import uuid
from mcp.server.fastmcp import FastMCP

from agent.graph import agent_graph
from langgraph.types import Command
from sqlmodel import Session, select
from core.db.engine import engine
from core.models.models import Table, HttpExtractor, ExtractorStatus
from langfuse import observe

from agent.config import settings
from agent.llm import UnknownModelError, available_models, check_model, selected_model
from agent.row_security import enable_from_settings
from agent.row_security.identity import verified_caller
from agent.utils.failures import run_failure

logger = logging.getLogger(__name__)

mcp = FastMCP("Text2SQL Agent")


def _with_selected_model(tool):
    """Run the tool with the caller's `model` (checked against LLM_BASE_URL's /models) for every LLM call in it."""

    @functools.wraps(tool)
    async def wrapper(*args, **kwargs):
        model = kwargs.get("model")
        if model:
            try:
                await asyncio.to_thread(check_model, model)
            except UnknownModelError as e:
                return json.dumps({"error": str(e)})
            except Exception as e:  # noqa: BLE001 — the endpoint's model list couldn't be read (timeout, connection)
                return json.dumps({"error": f"Could not check the model '{model}': {e}"})
        with selected_model(model):
            return await tool(*args, **kwargs)

    return wrapper


def _request_headers():
    """The HTTP headers of the tool call being served; None without an HTTP request (stdio)."""
    try:
        return mcp.get_context().request_context.request.headers
    except Exception:  # noqa: BLE001 — no request context
        return None


def _as_verified_caller(tool):
    """With row security on, run the tool as the user a trusted service named (agent.row_security.identity)."""
    return verified_caller(tool, _request_headers, lambda: settings.MCP_SERVICE_SECRET)


@mcp.tool()
async def list_models() -> str:
    """The models available at the configured LLM endpoint (for a model picker) and the default model.

    Read live from the endpoint's OpenAI-compatible /models (briefly cached).
    """
    try:
        models = await asyncio.to_thread(available_models)
    except Exception as e:  # noqa: BLE001 — the picker shows the error; chat still works on the default
        # not "error": callers treat that as a failed call — here the default model still works
        return json.dumps({"models": [], "default": settings.LLM_MODEL, "list_error": f"Could not list models: {e}"})
    return json.dumps({"models": models, "default": settings.LLM_MODEL})


async def _invoke_graph(graph_input, config: dict) -> tuple[dict | None, Exception | None]:
    """Run the structured graph; an exception (e.g. the model server answered 500) is returned, not raised."""
    try:
        return await agent_graph.ainvoke(graph_input, config=config), None
    except Exception as exc:
        logger.exception("structured agent run %s failed", config.get("configurable", {}).get("thread_id"))
        return None, exc


def failed_response(thread_id: str, exc: Exception) -> str:
    """A run that raised: `error` says why (callers retry e.g. a rate limit), and it isn't "unanswerable" — the
    question may be fine. The backend shows `error` as the request's error (HTTP 400) instead of a bare 502."""
    reason = run_failure(exc)
    return json.dumps({
        "thread_id": thread_id,
        "status": "completed",
        "error": reason,
        "summary": f"⚠️ לא התקבלה תשובה: {reason}",
        "sql_query": None,
        "result": None,
        "execution_path": [],
        "is_unanswerable": False,
    })


def completed_response(thread_id: str, result: dict, sql_query: str | None, trace_id: str | None,
                       is_unanswerable: bool) -> str:
    """The structured agent's answer as JSON, with its result (up to RESULT_MAX_ROWS rows + total_rows)."""
    return json.dumps(
        {
            "thread_id": thread_id,
            "status": "completed",
            "summary": result.get("summary", ""),
            "raw_data_ref": result.get("raw_data_ref"),
            "sql_query": sql_query,
            "sql_explanation": result.get("sql_explanation"),
            "result": result.get("final_result"),
            "trace_id": trace_id,
            "execution_path": result.get("execution_path", []),
            "is_unanswerable": is_unanswerable,
        },
        default=str,  # result rows hold Trino values (date, datetime, Decimal)
    )


@mcp.tool()
@observe()
@_with_selected_model
@_as_verified_caller
async def chat_with_agent(
    connection_id: int,
    query: str | None = None,
    thread_id: str | None = None,
    resume_value: str | dict | None = None,
    allowed_tables: list[str] | None = None,
    allowed_statuses: list[str] | None = None,
    extractors: list[str] | None = None,
    active_skills: list[str] | None = None,
    execution_mode: str | None = None,
    hitl_enabled: bool = True,
    model: str | None = None,
) -> str:
    """Run the legacy Text2SQL agent (LangGraph workflow) to answer database queries.

    The Deep Agent is a separate tool: `deep_agent`.

    Args:
        query:          The natural language question to answer.
        thread_id:      Optional thread ID for session continuity.
        resume_value:   HITL resume payload (pass after receiving an interrupt).
        allowed_tables: Restrict the agent to specific tables.
        allowed_statuses: Filter tables by status.
        extractors:     List of extractor names/IDs to use.
        active_skills:  List of Jeen skill UUIDs to inject.
        execution_mode: Named configuration preset (e.g. 'cost_saving',
                        'high_quality', 'benchmark'). Overrides flag defaults
                        for this invocation only.
        hitl_enabled:   If False, skip all human-in-the-loop interrupts.
        model:          A model from list_models, used for every LLM call of this request. Omit for the defaults.
    """
    thread_id = thread_id or str(uuid.uuid4())
    
    langfuse_handler = None
    try:
        from core.langfuse import get_langfuse_handler
        langfuse_handler = get_langfuse_handler()
        callbacks = [langfuse_handler] if langfuse_handler else []
    except Exception:
        callbacks = []

    config = {
        "configurable": {"thread_id": thread_id},
        "callbacks": callbacks,
    }

    if resume_value is not None:
        state_snapshot = await agent_graph.aget_state(config)
        if not state_snapshot.values:
            return json.dumps(
                {
                    "error": f"Thread ID '{thread_id}' not found or has no active session."
                }
            )

        update_dict = {
            "last_error": None,
            "trino_error": None,
            "escalated": None,
            "escalation_reason": None,
            "refinement_count": 0,
        }

        # If paused at a node breakpoint (interrupt_before), manually map the resume
        # value into the state, since Command(resume=) only targets dynamic interrupt()
        if state_snapshot.next:
            if isinstance(resume_value, str):
                update_dict["feedback"] = resume_value
            elif isinstance(resume_value, dict) and "feedback" in resume_value:
                update_dict["feedback"] = resume_value["feedback"]

        result, failure = await _invoke_graph(Command(update=update_dict, resume=resume_value), config)
        if failure is not None:
            return failed_response(thread_id, failure)
    else:
        if not query:
            return json.dumps({"error": "Query is required for new chat session."})

        if allowed_tables:
            with Session(engine) as session:
                all_tables = session.exec(select(Table)).all()
                for allowed in allowed_tables:
                    exists = False
                    for t in all_tables:
                        if (
                            t.id == allowed
                            or t.name == allowed
                            or f"{t.schema_name}.{t.name}" == allowed
                        ):
                            exists = True
                            break
                    if not exists:
                        return json.dumps(
                            {"error": f"Table '{allowed}' does not exist."}
                        )

        active_extractors = []
        with Session(engine) as session:
            if extractors:
                for ext_name_or_id in extractors:
                    ext = session.exec(
                        select(HttpExtractor).where(
                            (HttpExtractor.id == ext_name_or_id)
                            | (HttpExtractor.name == ext_name_or_id)
                        )
                    ).first()
                    if not ext:
                        return json.dumps(
                            {"error": f"Extractor '{ext_name_or_id}' does not exist."}
                        )
                    active_extractors.append({"name": ext.name, "url": ext.url})
            else:
                prod_extractors = session.exec(
                    select(HttpExtractor).where(
                        HttpExtractor.status == ExtractorStatus.production
                    )
                ).all()
                for ext in prod_extractors:
                    active_extractors.append({"name": ext.name, "url": ext.url})

        result, failure = await _invoke_graph(
            {
                "user_query": query,
                "allowed_tables": allowed_tables,
                "allowed_statuses": allowed_statuses,
                "active_extractors": active_extractors,
                "active_skills": active_skills,
                "execution_mode": execution_mode,
                "non_interactive": not hitl_enabled,
                "connection_id": connection_id,
            },
            config,
        )
        if failure is not None:
            return failed_response(thread_id, failure)

    # Get trace_id from the Langfuse handler if available
    trace_id = getattr(langfuse_handler, "last_trace_id", None) if langfuse_handler else None
    
    if langfuse_handler and hasattr(langfuse_handler, "flush"):
        langfuse_handler.flush()

    from agent.langfuse_client import langfuse_client
    langfuse_client.flush()

    from agent.utils.sql import resolve_wkt_polygons
    final_state = await agent_graph.aget_state(config)
    locations = final_state.values.get("locations_dict")
    
    # Check if interrupted by `interrupt()` function
    if final_state.interrupts:
        interrupt_val = final_state.interrupts[-1].value
        raw_sql = final_state.values.get("sql_query") or (interrupt_val.get("sql_query") if isinstance(interrupt_val, dict) else None)
        return json.dumps(
            {
                "thread_id": thread_id,
                "status": "interrupted",
                "interrupt_details": interrupt_val,
                "sql_query": resolve_wkt_polygons(raw_sql, locations),
                "sql_explanation": interrupt_val.get("sql_explanation") if isinstance(interrupt_val, dict) else None,
                "trace_id": trace_id,
                "execution_path": final_state.values.get("execution_path", []),
            }
        )
        
    # Check if interrupted by `interrupt_before` breakpoint
    if final_state.next:
        next_node = final_state.next[0]
        # Build an artificial interrupt detail based on state
        interrupt_val = {
            "type": "hitl_escalation",
            "reason": final_state.values.get("escalation_reason", f"Paused before {next_node}"),
        }
        return json.dumps(
            {
                "thread_id": thread_id,
                "status": "interrupted",
                "interrupt_details": interrupt_val,
                "sql_query": resolve_wkt_polygons(final_state.values.get("sql_query"), locations),
                "trace_id": trace_id,
                "execution_path": final_state.values.get("execution_path", []),
            }
        )

    is_unans = False
    if final_state.values.get("ambiguity_type") == "unanswerable" or final_state.values.get("failure_reason"):
        is_unans = True

    return completed_response(thread_id, result, resolve_wkt_polygons(result.get("sql_query"), locations), trace_id,
                              is_unans)

@mcp.tool()
@observe()
@_with_selected_model
@_as_verified_caller
async def deep_agent(
    connection_id: int,
    query: str | None = None,
    thread_id: str | None = None,
    resume_value: str | dict | None = None,
    hitl_enabled: bool = True,
    user_id: str | None = None,
    timeout_s: float | None = None,
    model: str | None = None,
) -> str:
    """Run the Deep Agent to answer a question about the connection's data.

    Returns the same response shape as chat_with_agent, plus verification / executed /
    semantic_validation / confidence.

    Args:
        connection_id:  The connection whose catalog the agent answers against.
        query:          The natural language question (a new thread).
        thread_id:      Continue a Deep Agent thread; omit to start a new one.
        resume_value:   The user's answer to a clarifying question (a string or {"feedback": ...}).
        hitl_enabled:   If False, a clarifying question comes back as the completed answer instead of a pause.
        user_id:        End-user id for tracing.
        timeout_s:      How long the caller waits: the run is cancelled when it expires. Omit for no limit.
        model:          A model from list_models — the agent and its reviewer. Omit for the default.
    """
    return json.dumps(await _deep_chat(connection_id, query, thread_id, resume_value, hitl_enabled, user_id, timeout_s,
                                       model), default=str)


async def _deep_chat(connection_id, query, thread_id, resume_value, hitl_enabled, user_id, timeout_s=None,
                     model=None) -> dict:
    from deep_agent.service import run_deep_chat

    response = await run_deep_chat(
        connection_id=connection_id,
        query=query,
        thread_id=thread_id or str(uuid.uuid4()),
        resume_value=resume_value,
        user_id=user_id,
        timeout_s=timeout_s,
        model=model,
    )
    if not hitl_enabled and response.get("status") == "interrupted":
        # Non-interactive callers get the clarifying question as the answer instead of a pause.
        question = (response.get("interrupt_details") or {}).get("reason", "")
        response = {**response, "status": "completed", "summary": question, "interrupt_details": None,
                    "is_unanswerable": True}
    return response


@mcp.tool()
async def suggest_fixes(thread_id: str, category: str) -> str:
    """Generate quick fix suggestions during an interruption."""
    from agent.llm import get_llm
    from pydantic import BaseModel, Field
    
    state_snapshot = await agent_graph.aget_state({"configurable": {"thread_id": thread_id}})
    if not state_snapshot.values:
        return "[]"
    
    sql_query = state_snapshot.values.get("sql_query", "")
    jeen_catalog = state_snapshot.values.get("jeen_catalog", "")
    user_query = state_snapshot.values.get("user_query", "")
    runtime_flags = state_snapshot.values.get("runtime_flags", {})
    
    llm = get_llm(node="routing", runtime_flags=runtime_flags)
    
    class Fixes(BaseModel):
        suggestions: list[str] = Field(description="2-3 short, actionable suggested fixes (under 60 chars each)")
        
    prompt = f"""
    The user rejected the agent's Text2SQL output with category '{category}'.
    User Query: {user_query}
    Current SQL: {sql_query}
    Current Plan: {jeen_catalog}
    
    Provide 2-3 short, distinct button labels for the user to quickly apply a fix.
    For example: "GROUP BY date instead of month", "Include cancelled orders", "Filter by region".
    """
    
    structured_llm = llm.with_structured_output(Fixes, method="json_schema")
    try:
        res = await structured_llm.ainvoke(prompt)
        if isinstance(res, dict):
            suggestions = res.get("suggestions", [])
        else:
            suggestions = res.suggestions
        return json.dumps(suggestions)
    except Exception as e:
        return json.dumps([])


def _strip_schema_titles(schema):
    if isinstance(schema, dict):
        return {k: _strip_schema_titles(v) for k, v in schema.items() if k != "title"}
    elif isinstance(schema, list):
        return [_strip_schema_titles(item) for item in schema]
    return schema


for _tool in mcp._tool_manager.list_tools():
    _tool.parameters = _strip_schema_titles(_tool.parameters)


if __name__ == "__main__":
    enable_from_settings(settings)
    mcp.run(transport="stdio")

