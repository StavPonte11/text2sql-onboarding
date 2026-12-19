"""
Row-level security for the Text2SQL agents, enforced where SQL is executed. See docs/row_security.md.

PROTOTYPE, off by default: nothing changes until a service calls enable().
"""

from agent.row_security.guard import RowSecurity, acting_as, disable, enable

__all__ = ["RowSecurity", "acting_as", "disable", "enable"]
