"""What a restricted user is shown of the catalog: their tables only, and no value lists of filtered tables."""

import pytest

from agent.row_security.catalog import restrict_catalog
from agent.row_security.policy import (
    AccessPolicy,
    AreaFilter,
    TableName,
    TableRule,
    ValuesFilter,
)

CATALOG = """# Database Schema

## Columns
"mem"."demo"."incidents": Emergency incidents
  - "id" (bigint) [semantic_type=id]: Id
  - "unit" (varchar) [semantic_type=categorical]: Unit — values (all): 'alpha', 'bravo'
  - "note" (varchar): Notes — values (examples): 'a', 'b'
"mem"."demo"."stations": Stations
  - "name" (varchar): Station name — values (all): 'north', 'south'
"mem"."demo"."salaries": Staff salaries
  - "amount" (double): Amount
"mem"."demo"."all_incidents": View of all incidents
  - "id" (bigint): Id

## Relationships
"mem"."demo"."incidents"."id" -> "mem"."demo"."stations"."id"
"mem"."demo"."salaries"."id" -> "mem"."demo"."incidents"."id"
"mem"."demo"."incidents"."unit" -> "mem"."demo"."units"."code"
"""


def policy(**tables):
    return AccessPolicy(
        "u", {TableName.parse(k.replace("__", ".")): v for k, v in tables.items()}
    )


AREA = TableRule(
    (
        AreaFilter(
            areas=("POLYGON((0 0,1 0,1 1,0 0))",), lon_column="lon", lat_column="lat"
        ),
    )
)
OPEN = TableRule()


def test_only_tables_with_a_rule_are_shown():
    shown = restrict_catalog(
        CATALOG, policy(mem__demo__incidents=OPEN, mem__demo__stations=OPEN)
    )
    assert '"incidents"' in shown and '"stations"' in shown
    assert "salaries" not in shown and "all_incidents" not in shown


def test_the_columns_of_a_hidden_table_go_with_it():
    shown = restrict_catalog(CATALOG, policy(mem__demo__incidents=OPEN))
    assert (
        "Station name" not in shown
        and "Staff salaries" not in shown
        and "Amount" not in shown
    )


def test_relationship_lines_naming_a_hidden_table_are_dropped():
    shown = restrict_catalog(CATALOG, policy(mem__demo__incidents=OPEN))
    assert "salaries" not in shown and "stations" not in shown
    assert (
        "units" not in shown
    )  # a table the catalog names but the user has no rule for


def test_a_relationship_between_two_shown_tables_stays():
    shown = restrict_catalog(
        CATALOG, policy(mem__demo__incidents=OPEN, mem__demo__stations=OPEN)
    )
    assert '"incidents"."id" -> "mem"."demo"."stations"."id"' in shown


def test_value_lists_of_a_filtered_table_are_withheld():
    """The list holds the values of every row, including rows the user may not see."""
    shown = restrict_catalog(
        CATALOG, policy(mem__demo__incidents=AREA, mem__demo__stations=OPEN)
    )
    assert "alpha" not in shown and "bravo" not in shown and "'a'" not in shown
    assert "Unit" in shown  # the column itself and its description stay
    assert "north" in shown  # an unfiltered table keeps its values


def test_value_lists_stay_when_the_table_has_no_filter():
    assert "alpha" in restrict_catalog(CATALOG, policy(mem__demo__incidents=OPEN))


def test_a_values_filter_also_withholds_value_lists():
    rule = TableRule((ValuesFilter("unit", ("alpha",)),))
    assert "bravo" not in restrict_catalog(CATALOG, policy(mem__demo__incidents=rule))


def test_a_user_with_no_tables_sees_none_and_is_told_so():
    shown = restrict_catalog(CATALOG, policy())
    assert "incidents" not in shown and "stations" not in shown
    assert "no access" in shown.lower()


def test_a_catalog_in_a_format_we_cannot_read_is_refused_not_shown():
    with pytest.raises(ValueError):
        restrict_catalog(
            "Some other format\n\nwith tables: incidents, stations",
            policy(mem__demo__incidents=OPEN),
        )


def test_names_match_without_regard_to_case_and_quotes():
    text = 'MEM.Demo.Incidents: Incidents\n  - "id" (bigint): Id\n'
    assert "Incidents" in restrict_catalog(text, policy(mem__demo__incidents=OPEN))


# ── through the client both agents load the catalog with ─────────────────────

from agent.row_security import CatalogRefused, RowSecurity, acting_as, disable, enable  # noqa: E402
from agent.row_security.policy import AuthorizationUnavailable  # noqa: E402
from agent.utils.jeen_metadata_client import JeenMetadataClient  # noqa: E402


class _Provider:
    def __init__(self, policies):
        self.policies = policies

    def policy_for(self, principal):
        if principal not in self.policies:
            raise AuthorizationUnavailable(principal)
        return self.policies[principal]


@pytest.fixture
def client(monkeypatch):
    c = JeenMetadataClient.__new__(JeenMetadataClient)
    c._mcp_url, c._connection_id = "http://127.0.0.1:1", 1

    async def call(tool, arguments):
        return CATALOG

    monkeypatch.setattr(c, "_call", call, raising=False)
    yield c
    disable()


@pytest.mark.asyncio
async def test_the_client_returns_the_whole_catalog_while_row_security_is_off(client):
    assert await client.get_catalog_prompt(1) == CATALOG


@pytest.mark.asyncio
async def test_the_client_returns_only_the_acting_users_tables(client):
    enable(RowSecurity(_Provider({"gil": policy(mem__demo__incidents=AREA)})))
    with acting_as("gil"):
        shown = await client.get_catalog_prompt(1)
    assert "incidents" in shown and "salaries" not in shown and "alpha" not in shown


@pytest.mark.asyncio
async def test_the_client_refuses_without_a_verified_user(client):
    enable(RowSecurity(_Provider({})))
    with pytest.raises(CatalogRefused):
        await client.get_catalog_prompt(1)


@pytest.mark.asyncio
async def test_the_client_refuses_when_permissions_cannot_be_checked(client):
    enable(RowSecurity(_Provider({})))
    with acting_as("ron"), pytest.raises(CatalogRefused, match="try again later"):
        await client.get_catalog_prompt(1)


# ── a table that is not listed must not read as a table that does not exist ──


def test_when_tables_are_left_out_the_catalog_says_the_user_may_not_have_all_of_them():
    shown = restrict_catalog(CATALOG, policy(mem__demo__incidents=OPEN))
    assert "no access" in shown.lower() and "do not answer 0" in shown.lower()
    assert (
        "salaries" not in shown and "stations" not in shown
    )  # the note names no table


def test_a_catalog_with_nothing_left_out_has_no_such_note():
    everything = policy(
        mem__demo__incidents=OPEN,
        mem__demo__stations=OPEN,
        mem__demo__salaries=OPEN,
        mem__demo__all_incidents=OPEN,
    )
    assert "do not answer 0" not in restrict_catalog(CATALOG, everything).lower()
