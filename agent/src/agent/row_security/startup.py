"""
Turns row security on from the agent's settings. Called once at start-up (agent.main).

Off unless ROW_SECURITY_ENABLED. When on, anything missing stops the start: an agent that silently runs without
the protection it was told to have is the failure to avoid. Bindings come from the Jeen Metadata connection the
agent is configured for (JEEN_METADATA_CONNECTION_ID); a table with no binding there is denied, so a request for
another connection finds no permitted table rather than other people's rows.
"""

import re
from typing import Any

from agent.row_security.guard import RowSecurity, enable
from agent.row_security.jeen_bindings import JeenBindings
from agent.row_security.mirage import MiragePolicyProvider, MirageSettings

_MCP_SUFFIX = re.compile(r"/api/mcp/?$")


def enable_from_settings(settings: Any) -> bool:
    """Returns whether row security was turned on. Raises RuntimeError when it is wanted but not fully configured."""
    if not settings.ROW_SECURITY_ENABLED:
        return False
    mcp_url = settings.JEEN_METADATA_MCP_URL or ""
    jeen_url = settings.ROW_SECURITY_JEEN_API_URL or (
        _MCP_SUFFIX.sub("", mcp_url) if _MCP_SUFFIX.search(mcp_url) else ""
    )
    required = {
        "MIRAGE_URL": settings.MIRAGE_URL,
        "MIRAGE_API_KEY": settings.MIRAGE_API_KEY,
        "MCP_SERVICE_SECRET": settings.MCP_SERVICE_SECRET,
        "JEEN_METADATA_MCP_KEY": settings.JEEN_METADATA_MCP_KEY,
        "JEEN_METADATA_CONNECTION_ID": settings.JEEN_METADATA_CONNECTION_ID,
        "ROW_SECURITY_JEEN_API_URL (or a JEEN_METADATA_MCP_URL ending /api/mcp)": jeen_url,
    }
    if missing := [name for name, value in required.items() if not value]:
        raise RuntimeError(
            f"Row security is on (ROW_SECURITY_ENABLED) but not configured: {', '.join(missing)}"
        )
    bindings = JeenBindings(
        jeen_url, settings.JEEN_METADATA_MCP_KEY, settings.JEEN_METADATA_CONNECTION_ID
    )
    provider = MiragePolicyProvider(
        MirageSettings(
            base_url=settings.MIRAGE_URL,
            api_key=settings.MIRAGE_API_KEY,
            version=settings.MIRAGE_VERSION,
            reality_id=settings.MIRAGE_REALITY_ID,
            is_real=settings.MIRAGE_IS_REAL,
            policy_id=settings.MIRAGE_POLICY_ID,
            cache_ttl_s=settings.MIRAGE_CACHE_TTL_S,
        ),
        bindings,
    )
    enable(RowSecurity(provider))
    return True
