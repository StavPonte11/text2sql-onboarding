import json
import logging
from contextlib import asynccontextmanager
from typing import Any

import httpx
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.shared.exceptions import McpError

from app.config import settings

logger = logging.getLogger(__name__)


@asynccontextmanager
async def get_jeen_mcp_session(url: str | None = None):
    """
    Context manager for an MCP ClientSession connecting to the Jeen metadata
    server (JEEN_METADATA_MCP_URL, or `url`).
    """
    url = url or settings.JEEN_METADATA_MCP_URL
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


# list_prompt_tests returns at most this many tests per call
_PROMPT_TESTS_PAGE = 200


def _tool_json(result: Any, tool: str) -> Any:
    """The JSON a Jeen MCP tool answered with; raises when the tool reported an error."""
    text = next((c.text for c in result.content or [] if c.type == "text"), None)
    if getattr(result, "isError", False):
        raise RuntimeError(f"Jeen {tool} failed: {text or 'no details'}")
    return json.loads(text) if text else None


async def _list_prompt_tests(
    session: ClientSession, args: dict[str, Any]
) -> tuple[list[dict[str, Any]], str | None]:
    """Every test of one Prompt-tab set (all pages), and the set's query language."""
    tests: list[dict[str, Any]] = []
    language: str | None = None
    offset: int | None = 0
    while offset is not None:
        result = await session.call_tool(
            "list_prompt_tests",
            {**args, "limit": _PROMPT_TESTS_PAGE, "offset": offset},
        )
        data = _tool_json(result, "list_prompt_tests") or {}
        language = language or data.get("language")
        page = data.get("tests") or []
        tests.extend(page)
        next_offset = data.get("next_offset")
        # stop on an empty page too, so a server that keeps sending
        # next_offset can't loop forever
        offset = next_offset if page and next_offset is not None else None
    return tests, language


PROMPT_TESTS_TOOL = "list_prompt_tests"


def jeen_prompt_lab_url() -> str:
    """Where Jeen serves the Prompt tab's tests (keys with "Prompt lab" only)."""
    return settings.JEEN_PROMPT_LAB_MCP_URL or (
        settings.JEEN_METADATA_MCP_URL.rstrip("/") + "/prompt-lab"
    )


# What opening the prompt-lab endpoint answers when Jeen says, plainly, that this
# key may not use it (401/403: no "Prompt lab") or that it has no such endpoint
# (an older Jeen). Only these fall back to the main endpoint: a timeout, a DNS
# failure or a 5xx is raised, so a run fails loudly instead of quietly
# evaluating on the knowledge pairs.
_NO_PROMPT_LAB_ACCESS = {401, 403}
_NO_PROMPT_LAB_ENDPOINT = 404
# The MCP client turns a 404 on initialize into this JSON-RPC error
_SESSION_TERMINATED = 32600


def _prompt_lab_refusal(exc: BaseException) -> int | None:
    """
    401, 403 or 404 when opening the prompt-lab endpoint failed because Jeen
    answered so, else None. The status is inside the MCP client's
    ExceptionGroup (an httpx.HTTPStatusError), or, for a 404, a "Session
    terminated" McpError.
    """
    stack, seen = [exc], set()
    while stack:
        error = stack.pop()
        if error is None or id(error) in seen:
            continue
        seen.add(id(error))
        if isinstance(error, httpx.HTTPStatusError):
            status = error.response.status_code
            if status in _NO_PROMPT_LAB_ACCESS or status == _NO_PROMPT_LAB_ENDPOINT:
                return status
            return None
        if isinstance(error, McpError) and error.error.code == _SESSION_TERMINATED:
            return _NO_PROMPT_LAB_ENDPOINT
        stack.extend(getattr(error, "exceptions", None) or ())
        stack.extend((error.__cause__, error.__context__))
    return None


async def _has_prompt_tests(session: ClientSession) -> bool:
    return PROMPT_TESTS_TOOL in {t.name for t in (await session.list_tools()).tools}


async def _prompt_tests(
    session: ClientSession, connection_id: int
) -> tuple[list[dict[str, Any]], str]:
    """The connection's own Prompt-tab tests, else the general set; and which."""
    tests, language = await _list_prompt_tests(
        session, {"scope": "override", "connection_id": connection_id}
    )
    if tests:
        return tests, "override"
    tests, _ = await _list_prompt_tests(
        session, {"scope": "default", "language": language or "sql"}
    )
    return tests, "default"


def _as_golden_questions(
    tests: list[dict[str, Any]], scope: str
) -> list[dict[str, Any]]:
    return [
        {
            "question": test.get("question"),
            "query": test.get("reference_query"),
            "prompt_test_id": test.get("id"),
            "prompt_test_scope": scope,
        }
        for test in tests
    ]


async def _knowledge_pairs(
    session: ClientSession, connection_id: int
) -> list[dict[str, Any]]:
    """The connection's curated question -> query knowledge pairs (get_sql_pairs)."""
    data = _tool_json(
        await session.call_tool("get_sql_pairs", {"connection_id": connection_id}),
        "get_sql_pairs",
    )
    if isinstance(data, dict):
        return data.get("sql_pairs") or []
    return data if isinstance(data, list) else []


async def fetch_jeen_sql_pairs(connection_id: int) -> list[dict[str, Any]]:
    """
    The connection's golden questions: the tests on Jeen's Prompt tab, each as
    {"question", "query" (its reference query), "prompt_test_id", "prompt_test_scope"}.

    The connection's own tests (its "override" set) when it has any; otherwise
    the general ("default") set every connection shares, in the connection's
    query language.

    Jeen serves the tests on its prompt-lab endpoint, to keys with "Prompt
    lab" turned on; an older Jeen served them on the main endpoint. Not the
    knowledge pairs (get_sql_pairs) while Jeen has the tests: those are the
    few-shot examples the agent itself is given. A Jeen with no tests on
    either endpoint for this key gets them, as before the Prompt tab existed.
    """
    lab_url = jeen_prompt_lab_url()
    opened = False
    refusal: int | None = None
    try:
        async with get_jeen_mcp_session(lab_url) as session:
            opened = True
            if await _has_prompt_tests(session):
                return _as_golden_questions(
                    *await _prompt_tests(session, connection_id)
                )
    except Exception as e:
        if opened:
            logger.error(
                f"[JeenMetadata] Failed to fetch prompt tests for connection {connection_id}: {e}",
                exc_info=True,
            )
            raise
        refusal = _prompt_lab_refusal(e)
        if refusal is None:
            # Jeen didn't say no: it couldn't be reached (timeout, DNS, 5xx).
            # Falling back would quietly swap the golden questions for the
            # agent's own few-shot pairs, so fail instead.
            logger.error(
                f"[JeenMetadata] Could not open Jeen's prompt-lab endpoint {lab_url} "
                f"for connection {connection_id}: {e}",
                exc_info=True,
            )
            raise
        logger.warning(
            f"[JeenMetadata] Jeen prompt-lab endpoint {lab_url} answered {refusal}: "
            + (
                'this key may not use it (turn on "Prompt lab" for it in Jeen)'
                if refusal in _NO_PROMPT_LAB_ACCESS
                else "this Jeen has no prompt-lab endpoint"
            )
            + "; trying the main endpoint"
        )
    try:
        async with get_jeen_mcp_session() as session:
            if await _has_prompt_tests(session):
                return _as_golden_questions(
                    *await _prompt_tests(session, connection_id)
                )
            logger.warning(
                f"[JeenMetadata] Jeen has no {PROMPT_TESTS_TOOL} for this key"
                + (
                    ' (turn on "Prompt lab" for it in Jeen)'
                    if refusal in _NO_PROMPT_LAB_ACCESS
                    else ""
                )
                + f": connection {connection_id}'s golden questions are its knowledge pairs"
            )
            return await _knowledge_pairs(session, connection_id)
    except Exception as e:
        logger.error(
            f"[JeenMetadata] Failed to fetch golden questions for connection {connection_id}: {e}",
            exc_info=True,
        )
        raise


async def fetch_jeen_knowledge_questions(
    connection_id: int,
) -> list[dict[str, Any]]:
    """Fetch knowledge questions, categories, and tags for a connection from Jeen metadata MCP."""
    try:
        async with get_jeen_mcp_session() as session:
            result = await session.call_tool(
                "list_knowledge_questions", {"connection_id": connection_id}
            )
            if not result.content:
                return []
            first = result.content[0]
            if first.type != "text":
                return []
            data = json.loads(first.text)
            if isinstance(data, dict):
                return data.get("questions") or data.get("knowledge_questions") or []
            return data if isinstance(data, list) else []
    except Exception as e:
        logger.error(
            f"[JeenMetadata] Failed to fetch knowledge questions for connection {connection_id}: {e}",
            exc_info=True,
        )
        raise


def _normalized_tags(raw: Any) -> list[str]:
    """Tags as a list of names, whether Jeen sent names, objects or a comma list."""
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, list):
        return []
    names = [
        (tag.get("name") or tag.get("tag") or tag.get("label"))
        if isinstance(tag, dict)
        else tag
        for tag in raw
    ]
    return list(dict.fromkeys(str(n).strip() for n in names if n and str(n).strip()))


def _question_key(item: dict[str, Any]) -> str:
    return (item.get("question") or "").strip()


async def fetch_jeen_sql_pairs_with_tags(connection_id: int) -> list[dict[str, Any]]:
    """
    The connection's golden questions (its Prompt-tab tests), each with a
    normalized "tags" list. Prompt tests have no tags, so a test takes the tags
    of the knowledge question with the same text (list_knowledge_questions);
    if that fails the questions are still returned, without tags.
    """
    pairs = await fetch_jeen_sql_pairs(connection_id)
    knowledge_tags: dict[str, list[str]] = {}
    if pairs and any(pair.get("tags") is None for pair in pairs):
        try:
            knowledge_tags = {
                _question_key(item): _normalized_tags(item.get("tags"))
                for item in await fetch_jeen_knowledge_questions(connection_id)
            }
        except Exception as e:
            logger.warning(
                f"[JeenMetadata] No knowledge-question tags for connection {connection_id}: {e}"
            )
    return [
        {
            **pair,
            "tags": knowledge_tags.get(_question_key(pair), [])
            if pair.get("tags") is None
            else _normalized_tags(pair["tags"]),
        }
        for pair in pairs
    ]


async def save_jeen_sql_pair(
    connection_id: int,
    question: str,
    query: str,
    category: str | None = "General",
    tags: list[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Create or update a question -> SQL query knowledge pair in Jeen metadata MCP."""
    try:
        arguments: dict[str, Any] = {
            "connection_id": connection_id,
            "question": question,
            "query": query,
            "category": category or "General",
            "tags": tags if tags is not None else [],
            "dry_run": dry_run,
        }
        async with get_jeen_mcp_session() as session:
            result = await session.call_tool("save_knowledge_pair", arguments=arguments)
            if not result.content:
                return {"status": "ok"}
            first = result.content[0]
            if first.type == "text":
                try:
                    return json.loads(first.text)
                except json.JSONDecodeError:
                    return {"text": first.text}
            return {"status": "ok"}
    except Exception as e:
        logger.error(
            f"[JeenMetadata] Failed to save knowledge pair for connection {connection_id}: {e}",
            exc_info=True,
        )
        raise
