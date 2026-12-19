"""
A hook every Trino connection made by core.trino passes through. Empty by default. A service that must control
what runs (e.g. row-level security, agent.row_security) registers a wrapper at start-up. No dependencies.
"""

from typing import Any, Callable

ConnectionGuard = Callable[[Any], Any]

_guard: ConnectionGuard | None = None


def set_connection_guard(guard: ConnectionGuard | None) -> None:
    global _guard
    _guard = guard


def get_connection_guard() -> ConnectionGuard | None:
    return _guard


def guarded(connection: Any) -> Any:
    return _guard(connection) if _guard else connection
