"""
Who a request is for.

The platform's convention for services behind llm-core (see mcp-client-service): a caller that presents the shared
service secret in `x-jeen-mcp-service-secret` is a trusted service, and the user it names in `x-jeen-user-id` is
taken as sent. Anyone else is not trusted to name a user, so a user header sent without the secret, a wrong secret,
a `user_id` tool argument and anything a model wrote count for nothing.

Verifying a user's own JWT (the other path of that convention) is not done here: it needs a JWT library the agent
does not depend on yet. Until then, a request without the service secret has no verified user and, with row
security on, is refused.
"""

import functools
import json
from collections.abc import Awaitable, Callable, Mapping
from hmac import compare_digest
from typing import Any

from agent.row_security.guard import acting_as, is_enabled

SECRET_HEADER = "x-jeen-mcp-service-secret"
USER_HEADER = "x-jeen-user-id"

NO_VERIFIED_USER = "no verified user for this request: row security is on, and the caller did not prove who it is"


def verified_principal(
    headers: Mapping[str, str] | None, secret: str | None
) -> str | None:
    """The user a trusted service named, else None."""
    if not headers or not secret:
        return None
    lowered = {k.lower(): v for k, v in headers.items()}
    presented = lowered.get(SECRET_HEADER)
    if not presented or not compare_digest(presented.encode(), secret.encode()):
        return None
    user = (lowered.get(USER_HEADER) or "").strip()
    return user or None


def verified_caller(
    tool: Callable[..., Awaitable[str]],
    headers_of: Callable[[], Mapping[str, str] | None],
    secret_of: Callable[[], str | None],
) -> Callable[..., Awaitable[str]]:
    """Run `tool` as the verified user; with row security on and no verified user, don't run it.

    While row security is off the tool runs as before.
    """

    @functools.wraps(tool)
    async def wrapper(*args: Any, **kwargs: Any) -> str:
        if not is_enabled():
            return await tool(*args, **kwargs)
        principal = verified_principal(headers_of(), secret_of())
        if principal is None:
            return json.dumps({"error": NO_VERIFIED_USER})
        with acting_as(principal):
            return await tool(*args, **kwargs)

    return wrapper
