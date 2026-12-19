"""
Attacks against a real Trino, through the connection both agents use.

    docker run --rm -p 58080:8080 trinodb/trino:443
    RLS_TRINO_PORT=58080 uv run pytest tests/row_security
"""

import json
import os

import pytest
import trino

from agent.row_security import RowSecurity, acting_as, disable, enable
from agent.row_security.policy import (
    AccessPolicy,
    AuthorizationUnavailable,
    TableRule,
    ValuesFilter,
)
from agent.utils.query_result import run_query
from core import trino as core_trino
from core.config import settings
from deep_agent.tools.sql import execute_trino_query, get_sample_rows, validate_sql

from .conftest import name, north_policy

pytestmark = [
    pytest.mark.real_e2e,
    pytest.mark.skipif(
        not os.getenv("RLS_TRINO_PORT"), reason="set RLS_TRINO_PORT to a running Trino"
    ),
]

E = "memory.default.events"
U = "memory.default.units"


def admin(sql):
    cur = trino.dbapi.connect(
        host="localhost", port=int(os.environ["RLS_TRINO_PORT"]), user="admin"
    ).cursor()
    cur.execute(sql)
    return cur.fetchall()


@pytest.fixture(scope="module", autouse=True)
def data():
    for table in ("events", "units", "secret"):
        admin(f"DROP TABLE IF EXISTS memory.default.{table}")
    for view in ("v_events",):
        admin(f"DROP VIEW IF EXISTS memory.default.{view}")
    admin(f"""CREATE TABLE {E} AS SELECT * FROM (VALUES
        (1, 'north', 35.2, 32.9, 10, '11'), (2, 'north', 35.5, 33.0, 20, '22'),
        (3, 'south', 34.8, 31.2, 100, 'SECRET-south'), (4, 'center', 34.8, 32.1, 1000, 'SECRET-center'),
        (5, 'nocoord', CAST(NULL AS double), CAST(NULL AS double), 5, 'SECRET-nocoord')
    ) t(id, region, lon, lat, v, note)""")
    admin(
        f"CREATE TABLE {U} AS SELECT * FROM (VALUES ('north'), ('south'), ('center')) t(region)"
    )
    admin("CREATE TABLE memory.default.secret AS SELECT 1 AS x")
    admin(f"CREATE VIEW memory.default.v_events AS SELECT * FROM {E}")


class Policies:
    def __init__(self):
        self.by_principal = {"alice": north_policy()}

    def policy_for(self, principal):
        if principal not in self.by_principal:
            raise AuthorizationUnavailable("no answer for this principal")
        return self.by_principal[principal]


@pytest.fixture
def policies(monkeypatch):
    for key, value in {
        "TRINO_ENABLED": True,
        "TRINO_HOST": "localhost",
        "TRINO_PORT": int(os.environ["RLS_TRINO_PORT"]),
        "TRINO_HTTP_SCHEME": "http",
        "TRINO_PASSWORD": "",
        "TRINO_CERT_PATH": None,
        "TRINO_KEY_PATH": None,
        "TRINO_CATALOG": "memory",
        "TRINO_SCHEMA": "default",
        "TRINO_USER": "agent-test",
    }.items():
        monkeypatch.setattr(settings, key, value)
    core_trino._drop_reusable_connection()
    provider = Policies()
    enable(RowSecurity(provider))
    yield provider
    disable()
    core_trino._drop_reusable_connection()


def rows(sql):
    with acting_as("alice"):
        result = run_query(sql, reuse_connection=True)
    assert result.success, result.error_message
    return result.rows


def refused(sql, principal="alice"):
    with acting_as(principal):
        result = run_query(sql, reuse_connection=True)
    assert not result.success and not result.rows, result.rows
    assert "SECRET" not in (result.error_message or "")
    return result


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        (f"SELECT id FROM {E} ORDER BY 1", [[1], [2]]),
        (f"SELECT id FROM {E} WHERE region = 'south'", []),
        (f"SELECT id FROM {E} WHERE region = 'south' OR 1=1 ORDER BY 1", [[1], [2]]),
        (f"SELECT count(*), sum(v) FROM {E}", [[2, 30]]),
        (
            f"WITH events AS (SELECT * FROM {E}) SELECT id FROM events ORDER BY 1",
            [[1], [2]],
        ),
        (
            f"SELECT id FROM {E} UNION ALL SELECT id FROM {E} WHERE region = 'south' ORDER BY 1",
            [[1], [2]],
        ),
        (
            f"SELECT u.region, count(e.id) FROM {U} u LEFT JOIN {E} e ON e.region = u.region GROUP BY 1 ORDER BY 1",
            [["center", 0], ["north", 2], ["south", 0]],
        ),
        (f"SELECT (SELECT max(v) FROM {E})", [[20]]),
        (
            f"SELECT region FROM {U} WHERE region IN (SELECT region FROM {E})",
            [["north"]],
        ),
        (f"SELECT memory.default.events.id FROM {E} ORDER BY 1", [[1], [2]]),
    ],
)
def test_only_permitted_rows_come_back(policies, sql, expected):
    assert rows(sql) == expected


@pytest.mark.parametrize(
    "predicate",
    [
        "IF(region = 'south', fail(note), true)",
        "IF(v = 100, CAST(note AS integer), 1) = 1",
        "1 / (v - 100) > -1000",
        "IF(region = 'south', json_parse(note) IS NOT NULL, true)",
        "IF(region = 'center', regexp_like(note, '('), true)",
    ],
)
def test_errors_cannot_carry_hidden_values(policies, predicate):
    with acting_as("alice"):
        result = run_query(
            f"SELECT id FROM {E} WHERE {predicate} ORDER BY 1", reuse_connection=True
        )
    assert (
        "SECRET" not in f"{result.error_message} {result.trino_message} {result.rows}"
    )
    assert not result.success or result.rows == [[1], [2]]


def test_a_runtime_error_keeps_its_name_but_not_its_values(policies):
    result = refused(f"SELECT CAST(note AS date) FROM {E}")
    assert result.error_name == "INVALID_CAST_ARGUMENT"
    assert (
        "11" not in result.trino_message and "details withheld" in result.trino_message
    )


def test_a_compile_error_keeps_its_message_so_the_agent_can_fix_it(policies):
    result = refused(f"SELECT no_such_column FROM {E}")
    assert (
        result.error_name == "COLUMN_NOT_FOUND"
        and "no_such_column" in result.trino_message
    )


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM memory.default.secret",
        "SELECT * FROM memory.default.v_events",
        "SELECT * FROM events",
        "SELECT * FROM system.runtime.queries",
        f"SHOW STATS FOR {E}",
    ],
)
def test_refusals_look_like_query_errors(policies, sql):
    result = refused(sql)
    assert (
        result.error_name == "ROW_SECURITY_REFUSED"
        and result.error_type == "USER_ERROR"
    )


def test_a_view_is_refused_even_with_a_rule_for_it(policies):
    """Trino reads the view's base table, which the rewriter never saw: the independent check catches it."""
    policies.by_principal["alice"] = AccessPolicy(
        "alice", {name("v_events"): TableRule()}
    )
    assert "reads" in refused("SELECT * FROM memory.default.v_events").trino_message


def test_a_view_is_refused_next_to_its_own_base_table(policies):
    """Here the second check alone would pass: the view reads a table the query reads anyway."""
    policies.by_principal["alice"] = AccessPolicy(
        "alice", {**north_policy().tables, name("v_events"): TableRule()}
    )
    assert (
        "view"
        in refused(f"SELECT v.note FROM memory.default.v_events v, {E} e").trino_message
    )


def test_a_filter_column_the_table_lacks_is_not_taken_from_the_outer_query(policies):
    policies.by_principal["alice"] = AccessPolicy(
        "alice",
        {
            name("events"): TableRule(),
            name("units"): TableRule(
                (ValuesFilter("lon", (1,)),)
            ),  # units has no column "lon"
        },
    )
    result = refused(f"SELECT (SELECT count(*) FROM {U}) FROM (VALUES 1) o(lon)")
    assert result.error_name == "COLUMN_NOT_FOUND"


def test_without_a_principal_nothing_runs(policies):
    assert not run_query(f"SELECT * FROM {U}", reuse_connection=True).success


def test_without_a_policy_nothing_runs(policies):
    assert (
        refused(f"SELECT * FROM {U}", principal="mallory").error_name
        == "ROW_SECURITY_REFUSED"
    )


def test_revocation_takes_effect_on_the_next_query(policies):
    assert rows(f"SELECT count(*) FROM {U}") == [[3]]
    policies.by_principal["alice"] = AccessPolicy("alice", {})
    refused(f"SELECT count(*) FROM {U}")


def test_the_count_of_a_cut_result_is_filtered_too(policies):
    with acting_as("alice"):
        result = run_query(f"SELECT id FROM {E}", keep_rows=1, reuse_connection=True)
    assert result.total_rows == 2


def test_the_deep_agent_tools_are_covered(policies):
    with acting_as("alice"):
        sample = json.loads(get_sample_rows.invoke({"table_name": E}))
        executed = json.loads(
            execute_trino_query.invoke({"sql": f"SELECT id FROM {E} ORDER BY 1"})
        )
        valid = json.loads(validate_sql.invoke({"sql": f"SELECT id FROM {E}"}))
    assert {row[0] for row in sample["data"]["rows"]} == {1, 2}
    assert executed["data"]["rows"] == [[1], [2]]
    assert valid["ok"]
    assert not json.loads(get_sample_rows.invoke({"table_name": E}))[
        "ok"
    ]  # nobody is acting


def test_parameters_and_other_cursor_uses_are_refused(policies):
    with acting_as("alice"):
        cur = core_trino.get_trino_connection().cursor()
        with pytest.raises(trino.exceptions.TrinoUserError):
            cur.execute(f"SELECT * FROM {U} WHERE region = ?", ("north",))
        assert not hasattr(cur, "executemany")


def test_a_connection_kept_from_before_enforcement_is_not_reused(policies):
    disable()
    assert (
        core_trino._reusable_connection()
        .cursor()
        .__class__.__module__.startswith("trino")
    )
    enable(RowSecurity(policies))
    assert (
        core_trino._reusable_connection().cursor().__class__.__module__
        == "agent.row_security.guard"
    )


def test_without_enforcement_nothing_changes(policies):
    disable()
    core_trino._drop_reusable_connection()
    assert run_query(f"SELECT count(*) FROM {E}").rows == [[5]]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT n.name, r.name FROM tpch.tiny.nation n JOIN tpch.tiny.region r ON n.regionkey = r.regionkey ORDER BY 1",
        "WITH t AS (SELECT custkey, sum(CAST(totalprice AS decimal(18,2))) s FROM tpch.tiny.orders GROUP BY 1) "
        "SELECT * FROM t ORDER BY s DESC, custkey LIMIT 5",
        "SELECT orderstatus, count(*) c, rank() OVER (ORDER BY count(*) DESC) FROM tpch.tiny.orders GROUP BY 1 ORDER BY 1",
        "SELECT date_trunc('month', orderdate) m, max(totalprice) FROM tpch.tiny.orders "
        "WHERE orderdate BETWEEN DATE '1995-01-01' AND DATE '1995-03-31' GROUP BY 1 ORDER BY 1",
        "SELECT x, y FROM UNNEST(ARRAY[1, 2]) AS t(x) CROSS JOIN (VALUES 'a') v(y) ORDER BY 1",
        "SELECT name, TRY_CAST(name AS integer), name || '-' || CAST(nationkey AS varchar) FROM tpch.tiny.nation "
        "ORDER BY nationkey FETCH FIRST 3 ROWS ONLY",
        "SELECT regionkey, array_agg(name ORDER BY name), count_if(nationkey > 5) FROM tpch.tiny.nation "
        "GROUP BY GROUPING SETS ((regionkey), ()) ORDER BY 1",
    ],
)
def test_rewritten_queries_return_what_the_original_returns(policies, sql):
    everything = {
        name_: TableRule()
        for name_ in (core_name("nation"), core_name("region"), core_name("orders"))
    }
    policies.by_principal["alice"] = AccessPolicy("alice", everything)
    assert rows(sql) == [list(r) for r in admin(sql)]


def core_name(table):
    from agent.row_security.policy import TableName

    return TableName("tpch", "tiny", table)
