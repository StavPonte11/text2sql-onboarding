"""
Row-level security for the Text2SQL agents, enforced where SQL is executed. See docs/row_security.md.

PROTOTYPE, off by default: nothing changes until a service calls enable().
"""

from agent.row_security.guard import (
    UNAVAILABLE,
    CatalogRefused,
    RowSecurity,
    acting_as,
    denied_message,
    denied_table,
    disable,
    enable,
    notice,
    refusal_key,
    visible_catalog,
)
from agent.row_security.startup import enable_from_settings

__all__ = [
    "UNAVAILABLE",
    "CatalogRefused",
    "RowSecurity",
    "acting_as",
    "denied_message",
    "denied_table",
    "disable",
    "enable",
    "enable_from_settings",
    "notice",
    "refusal_key",
    "visible_catalog",
]
