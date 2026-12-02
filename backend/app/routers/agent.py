"""
agent.py — Backend proxy for the Text2SQL Agent MCP service.

The backend is the sole caller of the agent's MCP server.
The frontend never talks to the agent directly; it goes through these endpoints.

Endpoints:
  POST /agent/chat        — Start a new query or resume after human approval/rejection
"""

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

import redis.asyncio as redis
import requests
from core.db.engine import get_session
from core.models.models import Table, TableRead, TableStatus
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from pydantic import BaseModel
from sqlmodel import Session, select

from app.config import settings
from app.services.eval_question_trace import fetch_trace_observations

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agent", tags=["agent"])

# /chat waits settings.AGENT_READ_TIMEOUT_SECONDS for the agent. The deep agent is told a little less
# (timeout_s) so it stops the run and its "stopped" response still arrives before we give up.
AGENT_STOP_MARGIN_S = 10.0

# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class QueryApproval(BaseModel):
    approved: bool
    feedback: str | None = None


class ChatRequest(BaseModel):
    query: str | None = None
    thread_id: str | None = None
    resume_value: QueryApproval | str | dict | None = None
    allowed_tables: list[str] | None = None
    allowed_statuses: list[str] | None = None
    extractors: list[str] | None = None
    active_skills: list[str] | None = None
    execution_mode: str | None = None
    hitl_enabled: bool = True
    connection_id: int
    model: str | None = None  # one of GET /models; None = the agent's defaults


class DeepChatRequest(BaseModel):
    """A Deep Agent turn: only the arguments the deep_agent tool takes."""

    query: str | None = None
    thread_id: str | None = None
    resume_value: QueryApproval | str | dict | None = None
    hitl_enabled: bool = True
    connection_id: int
    model: str | None = (
        None  # one of GET /models — the agent and its reviewer; None = the default
    )


class ModelsResponse(BaseModel):
    models: list[str]  # what the agent's LLM endpoint serves (its /models)
    default: str | None = None  # used when no model is chosen
    list_error: str | None = (
        None  # the endpoint couldn't be listed; the default still works
    )


class SuggestFixesRequest(BaseModel):
    thread_id: str
    category: str


class ChatResponse(BaseModel):
    thread_id: str
    status: str  # "completed" | "interrupted"
    interrupt_details: dict | None = None
    summary: str | None = None
    raw_data_ref: str | None = None
    sql_query: str | None = None
    sql_explanation: str | None = None
    schema_plan: str | None = None
    trace_id: str | None = None
    execution_path: list[str] | None = None
    is_unanswerable: bool = False
    result: dict | None = (
        None  # The final result: columns, rows (first RESULT_MAX_ROWS), total_rows, total_rows_exact
    )
    verification: str | None = (
        None  # Deep Agent answer verification status (matched, not_executed, ...)
    )
    confidence: str | None = (
        None  # Deep Agent self-reported confidence (high / medium / low)
    )
    executed: bool | None = (
        None  # Deep Agent: the submitted final SQL ran and the rows are Trino's
    )
    recovered_from_text: bool | None = (
        None  # Deep Agent: final answer was written as text and recovered
    )
    semantic_validation: dict | None = (
        None  # Deep Agent: independent review (verdict, rounds, issues, response)
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _get_mcp_client():
    url = f"{settings.AGENT_URL}/mcp"
    async with streamablehttp_client(url) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            yield session


@asynccontextmanager
async def _get_jeen_mcp_client():
    url = settings.JEEN_METADATA_MCP_URL
    headers = (
        {"Authorization": f"Bearer {settings.JEEN_METADATA_MCP_KEY}"}
        if settings.JEEN_METADATA_MCP_KEY
        else {}
    )
    async with streamablehttp_client(url, headers=headers) as (
        read_stream,
        write_stream,
        _,
    ):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            yield session


def _http_exception_in(group: BaseExceptionGroup) -> HTTPException | None:
    """The HTTPException raised inside the MCP client's (possibly nested) task groups, if any."""
    for exc in group.exceptions:
        if isinstance(exc, HTTPException):
            return exc
        if isinstance(exc, BaseExceptionGroup) and (found := _http_exception_in(exc)):
            return found
    return None


async def _call_agent_mcp(tool_name: str, tool_arguments: dict) -> dict:
    """
    Connects to the agent MCP server over Streamable HTTP, initializes the session,
    calls `tool_name` (chat_with_agent or deep_agent), and returns the parsed result.
    """
    url = f"{settings.AGENT_URL}/mcp"
    logger.debug("Connecting to agent MCP: %s  args=%s", url, tool_arguments)

    try:
        async with streamablehttp_client(url) as (read_stream, write_stream, _):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()

                # Call the tool using the MCP client session
                result = await session.call_tool(
                    tool_name,
                    arguments=tool_arguments,
                    read_timeout_seconds=timedelta(
                        seconds=settings.AGENT_READ_TIMEOUT_SECONDS
                    ),
                )

                if not result.content:
                    raise HTTPException(
                        status_code=502, detail="Agent returned empty content."
                    )

                first = result.content[0]
                if first.type != "text":
                    raise HTTPException(
                        status_code=502, detail="Unexpected content type from agent."
                    )

                if getattr(result, "isError", False):
                    error_text = (
                        first.text
                        if first and hasattr(first, "text")
                        else "Unknown MCP Error"
                    )
                    raise HTTPException(
                        status_code=502, detail=f"Agent returned error: {error_text}"
                    )

                try:
                    tool_result = json.loads(first.text)
                except json.JSONDecodeError as exc:
                    raise HTTPException(
                        status_code=502,
                        detail=f"Agent returned non-JSON content: {first.text[:100]}... ({exc})",
                    )

                if "error" in tool_result:
                    raise HTTPException(status_code=400, detail=tool_result["error"])

                return tool_result

    except HTTPException:
        raise
    except BaseExceptionGroup as eg:
        http_exc = _http_exception_in(eg)
        if http_exc:
            raise http_exc
        logger.error(f"MCP client error: {eg}", exc_info=True)
        raise HTTPException(
            status_code=503, detail=f"Failed to communicate with Agent MCP: {eg}"
        )
    except Exception as exc:
        logger.error(f"MCP client error: {exc}", exc_info=True)
        raise HTTPException(
            status_code=503, detail=f"Failed to communicate with Agent MCP: {exc}"
        )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


def _resume_payload(
    resume_value: QueryApproval | str | dict | None,
) -> str | dict | None:
    return (
        resume_value.model_dump()
        if isinstance(resume_value, QueryApproval)
        else resume_value
    )


def _with_model(arguments: dict, model: str | None) -> dict:
    """Send `model` only when chosen, so the agent's defaults apply otherwise."""
    return {**arguments, "model": model} if model else arguments


@router.get("/models", response_model=ModelsResponse)
async def list_models() -> ModelsResponse:
    """The models the agent can use (read live from its LLM endpoint) and the default — for the model picker."""
    return ModelsResponse(**await _call_agent_mcp("list_models", {}))


@router.post("/chat", response_model=ChatResponse)
async def chat(request: ChatRequest) -> ChatResponse:
    """
    Start a new legacy-agent session or resume an interrupted one (the chat_with_agent MCP tool).

    - First call: provide `query` (and optionally `allowed_tables`, `allowed_statuses`, `extractors`).
    - Resume call: provide `thread_id` + `resume_value` (`{"approved": true}` or
      `{"approved": false, "feedback": "..."}`).

    The Deep Agent has its own endpoint: POST /deep/chat.
    """
    result = await _call_agent_mcp(
        "chat_with_agent",
        _with_model(
            {
                "query": request.query,
                "thread_id": request.thread_id,
                "resume_value": _resume_payload(request.resume_value),
                "allowed_tables": request.allowed_tables,
                "allowed_statuses": request.allowed_statuses,
                "extractors": request.extractors,
                "hitl_enabled": request.hitl_enabled,
                "connection_id": request.connection_id,
            },
            request.model,
        ),
    )
    return ChatResponse(**result)


@router.post("/deep/chat", response_model=ChatResponse)
async def deep_chat(request: DeepChatRequest) -> ChatResponse:
    """
    Start a new Deep Agent session or continue one (the deep_agent MCP tool).

    - First call: provide `query`.
    - Continue: provide the same `thread_id` + `resume_value` (the user's answer to a clarifying question).
    """
    result = await _call_agent_mcp(
        "deep_agent",
        _with_model(
            {
                "query": request.query,
                "thread_id": request.thread_id,
                "resume_value": _resume_payload(request.resume_value),
                "hitl_enabled": request.hitl_enabled,
                "connection_id": request.connection_id,
                # the deep agent stops its run then, so its "stopped" reply arrives before we give up
                "timeout_s": settings.AGENT_READ_TIMEOUT_SECONDS - AGENT_STOP_MARGIN_S,
            },
            request.model,
        ),
    )
    return ChatResponse(**result)


@router.get("/tables", response_model=list[TableRead])
def get_agent_tables(
    status: TableStatus | None = None, session: Session = Depends(get_session)
):
    """
    Internal endpoint for the agent and evaluation service to fetch available tables
    without requiring user SSO authentication.
    """
    q = select(Table)
    if status:
        q = q.where(Table.status == status)
    return session.exec(q).all()


@router.get("/stream/{thread_id}")
async def stream_agent_execution(thread_id: str):
    """Subscribe to Redis PubSub for agent graph execution events and yield them as SSE."""

    async def event_generator():
        r = None
        pubsub = None
        try:
            r = redis.from_url(
                settings.REDIS_URL, health_check_interval=30, retry_on_timeout=True
            )
            pubsub = r.pubsub()
            await pubsub.subscribe(f"agent_stream:{thread_id}")
            while True:
                try:
                    message = await pubsub.get_message(
                        ignore_subscribe_messages=True, timeout=1.0
                    )
                    if message and message["type"] == "message":
                        data = message["data"].decode("utf-8")
                        yield f"data: {data}\n\n"
                    else:
                        yield ": keep-alive\n\n"
                except (redis.exceptions.TimeoutError, TimeoutError) as e:
                    logger.debug("Redis read timeout, retrying... %s", e)
                    yield ": keep-alive\n\n"
                    continue
                except redis.exceptions.ConnectionError as e:
                    logger.warning(
                        "Redis connection error, attempting to reconnect... %s", e
                    )
                    await asyncio.sleep(1)
                    try:
                        if pubsub:
                            await pubsub.close()
                        pubsub = r.pubsub()
                        await pubsub.subscribe(f"agent_stream:{thread_id}")
                    except Exception as reconnect_err:
                        logger.error("Failed to reconnect to Redis: %s", reconnect_err)
                        await asyncio.sleep(2)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error("Unhandled error in event generator: %s", e, exc_info=True)
        finally:
            if pubsub:
                try:
                    await pubsub.unsubscribe()
                    await pubsub.close()
                except Exception:
                    pass
            if r:
                try:
                    await r.aclose()
                except Exception:
                    pass

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@router.get("/traces/{trace_id}")
async def get_trace_timeline(trace_id: str):
    """The trace's observations from Langfuse, normalized for the frontend timeline.

    Read through /v2/observations (Langfuse Cloud no longer serves the
    /traces/{id} API); an empty list while Langfuse hasn't received them yet.
    """
    try:
        observations = await asyncio.to_thread(fetch_trace_observations, trace_id)
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else 502
        text = exc.response.text if exc.response is not None else str(exc)
        raise HTTPException(status_code=status, detail=f"Langfuse error: {text}")
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"Langfuse error: {exc}")

    timeline = []
    for obs in observations:
        start_time_str = obs.get("startTime")
        end_time_str = obs.get("endTime")
        duration_ms = 0
        if start_time_str and end_time_str:
            try:
                start_dt = datetime.fromisoformat(start_time_str.replace("Z", "+00:00"))
                end_dt = datetime.fromisoformat(end_time_str.replace("Z", "+00:00"))
                duration_ms = int((end_dt - start_dt).total_seconds() * 1000)
            except Exception:
                pass

        timeline.append(
            {
                "span_name": obs.get("name") or obs.get("type"),
                "start_time": start_time_str,
                "duration_ms": duration_ms,
                # v2 names the token counts inputUsage/outputUsage
                "input_tokens": obs.get("inputUsage", obs.get("promptTokens")) or 0,
                "output_tokens": obs.get("outputUsage", obs.get("completionTokens"))
                or 0,
                "model": obs.get("model") or "N/A",
                "status": "success" if not obs.get("statusMessage") else "error",
                "input_preview": str(obs.get("input", "")),
                "output_preview": str(obs.get("output", "")),
            }
        )

    timeline.sort(key=lambda x: x["start_time"] or "")
    return timeline


@router.post("/suggest_fixes")
async def suggest_fixes(req: SuggestFixesRequest):
    """Generate quick fixes during HITL interruption via MCP."""
    try:
        async with _get_mcp_client() as session:
            result = await session.call_tool(
                "suggest_fixes",
                arguments={"thread_id": req.thread_id, "category": req.category},
                read_timeout_seconds=timedelta(
                    seconds=settings.AGENT_SUGGEST_FIXES_TIMEOUT_SECONDS
                ),
            )
            content = result.content[0].text
            return json.loads(content)
    except Exception as e:
        logger.error(f"Suggest fixes error: {e}")
        return []


@router.get("/connections")
async def list_connections():
    """Fetch list of connections from the Jeen MCP."""
    try:
        async with _get_jeen_mcp_client() as session:
            result = await session.call_tool(
                "list_connections",
                arguments={},
                read_timeout_seconds=timedelta(
                    seconds=settings.JEEN_MCP_READ_TIMEOUT_SECONDS
                ),
            )
            content = result.content[0].text
            return json.loads(content)
    except Exception as e:
        logger.error(f"List connections error: {type(e).__name__}: {e}")
        return {"connections": []}


@router.get("/connections/{connection_id}/tables")
async def list_connection_tables(connection_id: int):
    """Fetch all tables for a given connection from Jeen MCP (list_tables_rich)."""
    try:
        async with _get_jeen_mcp_client() as session:
            result = await session.call_tool(
                "list_tables_rich",
                arguments={"connection_id": connection_id},
                read_timeout_seconds=timedelta(
                    seconds=settings.JEEN_MCP_READ_TIMEOUT_SECONDS
                ),
            )
            content = result.content[0].text
            rows = json.loads(content)
            if not isinstance(rows, list):
                rows = []
            # Normalise to a consistent shape for the frontend
            tables = []
            for row in rows:
                name = row.get("name") or row.get("table_name") or ""
                tables.append(
                    {
                        "name": name,
                        "schema_name": row.get("schema_name")
                        or row.get("schema")
                        or "",
                        "catalog": row.get("catalog") or "",
                        "description": row.get("description") or "",
                        "row_count": row.get("rowCount") or row.get("row_count"),
                        "column_count": row.get("columnCount")
                        or row.get("column_count"),
                    }
                )
            return tables
    except Exception as e:
        logger.error(
            f"List connection tables error (connection_id={connection_id}): "
            f"{type(e).__name__}: {e}"
        )
        return []
