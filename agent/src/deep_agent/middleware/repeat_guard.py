"""
Don't run a tool call the agent already made in this turn with exactly the same arguments.

The model sometimes repeats one call over and over (e.g. the same value search dozens of times), each
repeat returning the same result and adding nothing. A repeated call whose earlier result can't change —
it succeeded, or failed with a user error such as COLUMN_NOT_FOUND — is answered "not run again" instead of
running. This bounds nothing: the agent keeps working, it just doesn't get the same result twice.

Calls that may legitimately repeat are never touched: a transient failure (connection, timeout) can be
retried, and `task` (a second review after checks), `submit_answer` and `write_todos` are left alone.
"""

import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, ToolMessage

from deep_agent.context import current_turn

NEVER_GUARDED = frozenset({"task", "submit_answer", "write_todos"})
_FINAL_RESULT = re.compile(r'"ok":\s*true|"type":\s*"USER_ERROR"|"name":\s*"FORBIDDEN_STATEMENT"')

NOT_RUN_AGAIN_PREFIX = "Not run again:"
NOT_RUN_AGAIN = ("Not run again: you already called `{name}` with exactly these arguments in this turn, and its "
                 "result above can't have changed. Repeating a call means this approach is stuck: re-read the question "
                 "and the catalog, then try a different table, column or condition — or, if you already have a "
                 "result that answers the question, submit it.")


def _key(name: str, args: Any) -> str:
    return name + json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)


def earlier_result(messages: list, tool_call: dict) -> ToolMessage | None:
    """This turn's earlier result of an identical call, when that result can't change on a rerun."""
    key = _key(tool_call["name"], tool_call.get("args"))
    turn = current_turn(messages)
    ids = {c["id"] for m in turn if isinstance(m, AIMessage) for c in m.tool_calls
           if c.get("id") != tool_call.get("id") and _key(c["name"], c.get("args")) == key}
    for m in turn:
        if isinstance(m, ToolMessage) and m.tool_call_id in ids and _FINAL_RESULT.search(m.text or ""):
            return m
    return None


class RepeatedCallGuardMiddleware(AgentMiddleware):
    """Answer an exact repeat of an earlier call in this turn with "not run again" (module docstring)."""

    def _repeat(self, request) -> ToolMessage | None:
        call = request.tool_call
        if call["name"] in NEVER_GUARDED:
            return None
        state = request.state if isinstance(request.state, dict) else {}
        if earlier_result(state.get("messages") or [], call) is None:
            return None
        return ToolMessage(NOT_RUN_AGAIN.format(name=call["name"]), tool_call_id=call["id"], name=call["name"])

    def wrap_tool_call(self, request, handler: Callable) -> Any:
        return self._repeat(request) or handler(request)

    async def awrap_tool_call(self, request, handler: Callable[..., Awaitable[Any]]) -> Any:
        return self._repeat(request) or await handler(request)
