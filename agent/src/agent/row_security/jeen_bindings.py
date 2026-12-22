"""
Table bindings from Jeen Metadata (GET /api/governance/bindings): which Mirage entity each table is and which
columns its row restrictions apply to. Without a usable answer there is no policy, so queries are refused.
"""

import json
import logging
import urllib.error
import urllib.request

from agent.row_security.mirage import ResourceBinding, load_bindings
from agent.row_security.policy import AuthorizationUnavailable

logger = logging.getLogger(__name__)


class JeenBindings:
    def __init__(
        self, base_url: str, api_key: str, connection_id: int, timeout_s: float = 5.0
    ) -> None:
        self._url = f"{base_url.rstrip('/')}/api/governance/bindings?connection_id={int(connection_id)}"
        self._api_key, self._connection_id, self._timeout_s = (
            api_key,
            int(connection_id),
            timeout_s,
        )

    def __call__(self) -> list[ResourceBinding]:
        request = urllib.request.Request(
            self._url,
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout_s) as response:
                answer = json.load(response)
            if answer["connection_id"] != self._connection_id:
                raise ValueError("answer is for another connection")
            return load_bindings(answer["bindings"])
        except (
            urllib.error.URLError,
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
        ) as e:
            logger.error("Jeen Metadata gave no usable bindings: %s", type(e).__name__)
            raise AuthorizationUnavailable(
                "Jeen Metadata gave no usable bindings"
            ) from None
