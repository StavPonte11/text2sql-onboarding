"""
Row-level security for the Text2SQL agents, enforced where SQL is executed. See docs/row_security.md.

PROTOTYPE, off by default: nothing changes until a service calls enable().
"""

from agent.row_security.guard import (
    UNAVAILABLE,
    RowSecurity,
    acting_as,
    denied_message,
    denied_table,
    disable,
    enable,
    notice,
    refusal_key,
)

__all__ = [
    "UNAVAILABLE",
    "RowSecurity",
    "acting_as",
    "denied_message",
    "denied_table",
    "disable",
    "enable",
    "notice",
    "refusal_key",
]
