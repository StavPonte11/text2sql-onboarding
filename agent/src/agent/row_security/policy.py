"""
What a principal may read, independent of where the decision came from.

A table with no rule can't be read. A rule with no filters gives every row; filters are combined with AND.
A new kind of row restriction is a new filter class here plus its predicate in rewriter._predicate.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol


class AuthorizationUnavailable(Exception):
    """No decision could be obtained. Callers must refuse: this never means "no restrictions"."""


@dataclass(frozen=True)
class TableName:
    catalog: str
    schema: str
    table: str

    def __post_init__(self) -> None:
        for field in (
            "catalog",
            "schema",
            "table",
        ):  # Trino identifiers ignore case, quoted or not
            object.__setattr__(self, field, getattr(self, field).lower())

    @classmethod
    def parse(cls, dotted: str) -> "TableName":
        parts = dotted.split(".")
        if len(parts) != 3 or not all(parts):
            raise ValueError(f"expected catalog.schema.table, got {dotted!r}")
        return cls(*parts)

    def __str__(self) -> str:
        return f"{self.catalog}.{self.schema}.{self.table}"


@dataclass(frozen=True)
class ValuesFilter:
    """Rows whose `column` is one of `values`. No values: no rows."""

    column: str
    values: tuple[str | int, ...]


@dataclass(frozen=True)
class AreaFilter:
    """Rows located inside any of `areas` (WKT, WGS84, longitude first). Rows with no location are excluded."""

    areas: tuple[str, ...]
    lon_column: str | None = None
    lat_column: str | None = None
    wkt_column: str | None = None  # a column holding WKT, instead of lon/lat


RowFilter = ValuesFilter | AreaFilter


@dataclass(frozen=True)
class TableRule:
    filters: tuple[RowFilter, ...] = ()


@dataclass(frozen=True)
class AccessPolicy:
    principal: str
    tables: Mapping[TableName, TableRule]


class PolicyProvider(Protocol):
    def policy_for(self, principal: str) -> AccessPolicy:
        """The principal's current policy. Raises AuthorizationUnavailable when there is no usable answer."""
