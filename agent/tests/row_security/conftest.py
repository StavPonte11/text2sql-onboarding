from agent.row_security.policy import (
    AccessPolicy,
    AreaFilter,
    TableName,
    TableRule,
    ValuesFilter,
)

NORTH = "POLYGON((34.9 32.6, 35.7 32.6, 35.7 33.3, 34.9 33.3, 34.9 32.6))"


def name(table: str) -> TableName:
    return TableName("memory", "default", table)


def north_policy(principal: str = "alice") -> AccessPolicy:
    """events: only points inside NORTH; units: every row; anything else: no access."""
    return AccessPolicy(
        principal,
        {
            name("events"): TableRule(
                (AreaFilter(areas=(NORTH,), lon_column="lon", lat_column="lat"),)
            ),
            name("units"): TableRule(),
            name("by_region"): TableRule((ValuesFilter("region", ("north",)),)),
        },
    )
