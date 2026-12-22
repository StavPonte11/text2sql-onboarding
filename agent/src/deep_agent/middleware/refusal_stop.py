"""
End the run when the same permission refusal comes back twice.

Row security (agent.row_security) refuses a query for a table the user may not read, or when their permissions
can't be checked. Neither changes with the SQL: rewording, another join or a view gives the same refusal, but the
model tries anyway, for minutes. The first refusal is left to the model (it may be one table among several); the
second for the same table, or the second "permissions could not be checked", ends the run with a plain message.

The message is the last model message of the turn, so it reaches the user the way the model's own explanation does
(final_result["model_note"]). `access_denied` records why the run ended, so the service doesn't repeat it as a notice.
"""

from collections import Counter
from typing import Any

from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain_core.messages import AIMessage, ToolMessage

from agent.row_security import denied_message, refusal_key
from deep_agent.context import current_turn


def repeated_refusal(messages: list) -> str | None:
    """The refusal this turn's tool results report at least twice (a table, or permissions-unavailable), else None."""
    keys = Counter(
        key
        for m in current_turn(messages)
        if isinstance(m, ToolMessage) and (key := refusal_key(m.text))
    )
    return next((key for key, n in keys.items() if n >= 2), None)


class RefusalStopMiddleware(AgentMiddleware):
    """End the run on a repeated permission refusal (module docstring)."""

    @hook_config(can_jump_to=["end"])
    def before_model(self, state, runtime) -> dict[str, Any] | None:
        key = repeated_refusal(state.get("messages") or [])
        if key is None:
            return None
        return {
            "messages": [AIMessage(denied_message(key))],
            "access_denied": key,
            "jump_to": "end",
        }

    @hook_config(can_jump_to=["end"])
    async def abefore_model(self, state, runtime) -> dict[str, Any] | None:
        return self.before_model(state, runtime)
