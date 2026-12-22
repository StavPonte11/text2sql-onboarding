"""
Policies from Mirage, joined with our bindings of Mirage entities to tables.

Request and response follow python-core-utils' WireMock mapping (mirage-permissions.json). The mock only ever
returns "digitalFilters": [], so the FILTER FORMAT BELOW IS OUR ASSUMPTION, to be replaced when the real
Mirage API documentation arrives. It is all in _filters().

    {"type": "geo_area", "wkt": ["POLYGON((…))", …]}            rows inside any of the areas
    {"type": "values", "field": "region", "values": [1, 2]}     rows with one of the values

Filters in one list are combined with AND. Anything not understood denies the table.

Bindings say which table and columns an entity means. Jeen Metadata owns them (jeen_bindings.py); a fixed
list also works, for tests. They are explicit: nothing is guessed from column names.
"""

import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from agent.row_security.policy import (
    AccessPolicy,
    AreaFilter,
    AuthorizationUnavailable,
    RowFilter,
    TableName,
    TableRule,
    ValuesFilter,
)

logger = logging.getLogger(__name__)

_WKT = re.compile(r"^\s*(MULTI)?POLYGON\s*\([\d\s().,+-]+\)\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class ResourceBinding:
    entity: str
    table: TableName
    lon_column: str | None = None
    lat_column: str | None = None
    wkt_column: str | None = None
    fields: Mapping[str, str] = field(default_factory=dict)  # Mirage field -> column
    allow_unfiltered: bool = False  # may "permitted, with no filters" mean every row?


def load_bindings(entries: list[dict[str, Any]]) -> list[ResourceBinding]:
    bindings = []
    for entry in entries:
        if unknown := set(entry) - {
            "entity",
            "table",
            "point",
            "wkt_column",
            "fields",
            "allow_unfiltered",
        }:
            raise ValueError(f"unknown binding keys: {sorted(unknown)}")
        point = entry.get("point")
        bindings.append(
            ResourceBinding(
                entity=entry["entity"],
                table=TableName.parse(entry["table"]),
                lon_column=point["lon"] if point else None,
                lat_column=point["lat"] if point else None,
                wkt_column=entry.get("wkt_column"),
                fields=dict(entry.get("fields", {})),
                allow_unfiltered=entry.get("allow_unfiltered") is True,
            )
        )
    if len({b.table for b in bindings}) != len(bindings) or len(
        {b.entity for b in bindings}
    ) != len(bindings):
        raise ValueError("each table and each entity may be bound once")
    return bindings


@dataclass(frozen=True)
class MirageSettings:
    base_url: str
    api_key: str
    version: str = "7"
    reality_id: str = "REAL0"
    is_real: bool = True
    policy_id: str = "1"
    timeout_s: float = 5.0
    cache_ttl_s: float = (
        30.0  # the longest a revocation can take to apply; 0 = ask every time
    )


class MiragePolicyProvider:
    def __init__(
        self,
        settings: MirageSettings,
        bindings: list[ResourceBinding] | Callable[[], list[ResourceBinding]],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings, self._clock = settings, clock
        self._bindings = bindings if callable(bindings) else lambda: bindings
        self._cache: dict[str, tuple[float, AccessPolicy]] = {}

    def policy_for(self, principal: str) -> AccessPolicy:
        cached = self._cache.get(principal)
        if cached and self._clock() < cached[0]:
            return cached[1]
        bindings = self._bindings()  # failures are never cached
        policy = self._translate(principal, self._fetch(principal, bindings), bindings)
        self._cache[principal] = (self._clock() + self._settings.cache_ttl_s, policy)
        return policy

    def _fetch(
        self, principal: str, bindings: list[ResourceBinding]
    ) -> Mapping[str, Any]:
        s = self._settings
        query = urllib.parse.urlencode(
            {
                "withSystemEntities": "false",
                "entityIds": ",".join(b.entity for b in bindings),
                "policyId": s.policy_id,
                "embed": "groups",
                "withFiltersNames": "false",
            }
        )
        url = f"{s.base_url.rstrip('/')}/users/{urllib.parse.quote(principal, safe='@')}/permissions?{query}"
        request = urllib.request.Request(
            url,
            headers={
                "X-Mirage-Key": s.api_key,
                "X-Mirage-Version": s.version,
                "X-Reality-Id": s.reality_id,
                "X-Is-Real": str(s.is_real).lower(),
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=s.timeout_s) as response:
                answer = json.load(response)[principal]
            if answer["realityId"] != s.reality_id or not isinstance(
                answer["permissions"], dict
            ):
                raise ValueError("unexpected answer")
        except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError) as e:
            logger.error("Mirage gave no usable permissions: %s", type(e).__name__)
            raise AuthorizationUnavailable(
                "Mirage gave no usable permissions"
            ) from None
        return answer["permissions"]

    def _translate(
        self,
        principal: str,
        permissions: Mapping[str, Any],
        bindings: list[ResourceBinding],
    ) -> AccessPolicy:
        tables: dict[TableName, TableRule] = {}
        for binding in bindings:
            try:
                read = permissions[binding.entity]["READ"]
                if read["isPermitted"] is not True:
                    continue
                filters = _filters(read["digitalFilters"], binding)
            except (KeyError, TypeError, ValueError) as e:
                if binding.entity in permissions:
                    logger.warning(
                        "Mirage permission for %s not understood, denying: %s",
                        binding.entity,
                        e,
                    )
                continue
            if filters or binding.allow_unfiltered:
                tables[binding.table] = TableRule(filters)
        return AccessPolicy(principal, tables)


def _filters(
    digital_filters: list[Any], binding: ResourceBinding
) -> tuple[RowFilter, ...]:
    """ASSUMED format (see the module docstring). Raises when anything is not exactly as expected."""
    if not isinstance(digital_filters, list):
        raise ValueError("digitalFilters is not a list")
    result: list[RowFilter] = []
    for item in digital_filters:
        if item.keys() == {"type", "wkt"} and item["type"] == "geo_area":
            areas = item["wkt"]
            located = binding.wkt_column or (binding.lon_column and binding.lat_column)
            if not (
                located
                and isinstance(areas, list)
                and areas
                and all(_WKT.match(a) for a in areas)
            ):
                raise ValueError("unusable geographic filter")
            result.append(
                AreaFilter(
                    tuple(areas),
                    binding.lon_column,
                    binding.lat_column,
                    binding.wkt_column,
                )
            )
        elif item.keys() == {"type", "field", "values"} and item["type"] == "values":
            values = item["values"]
            if not (
                isinstance(values, list) and all(type(v) in (str, int) for v in values)
            ):
                raise ValueError("unusable values filter")
            result.append(ValuesFilter(binding.fields[item["field"]], tuple(values)))
        else:
            raise ValueError("unknown filter")
    return tuple(result)
