"""
The name this process's queries carry in Trino (the `source` column of system.runtime.queries, the query
UI and event listeners). core.trino is shared by several services, so none is set here: a service that wants
its queries identified declares it once, when it is loaded. No dependencies, so declaring it is free.
"""

_source: str | None = None


def set_query_source(source: str) -> None:
    global _source
    _source = source


def get_query_source() -> str | None:
    """The declared name, or None (the Trino client's own default is used)."""
    return _source
