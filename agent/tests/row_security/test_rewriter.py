"""What the rewriter accepts, what it changes, and what it refuses (fail closed)."""

import pytest
import sqlglot
from sqlglot import exp

from agent.row_security.policy import AccessPolicy, TableName, TableRule, ValuesFilter
from agent.row_security.rewriter import Refused, rewrite

from .conftest import name, north_policy

E = "memory.default.events"
U = "memory.default.units"


def _events_reads_are_all_fenced(sql: str) -> int:
    """Every read of `events` must be the only source of a SELECT * … WHERE <filter>. Returns how many."""
    tree = sqlglot.parse_one(sql, read="trino")
    reads = [t for t in tree.find_all(exp.Table) if t.name.lower() == "events" and t.db]
    for table in reads:
        select = table.parent.parent
        assert isinstance(select, exp.Select), sql
        assert select.args.get("where") is not None, sql
        assert not select.args.get("joins"), sql
        assert "ST_CONTAINS" in select.args["where"].sql("trino").upper(), sql
    return len(reads)


@pytest.mark.parametrize(
    ("sql", "reads"),
    [
        (f"SELECT id FROM {E}", 1),
        (f"SELECT id FROM {E} WHERE region = 'south' OR 1=1", 1),
        (f"SELECT id FROM {E} a JOIN {E} b ON a.id = b.id", 2),
        (f"SELECT id FROM {E} UNION ALL SELECT id FROM {E}", 2),
        (f"WITH x AS (SELECT * FROM {E}) SELECT * FROM x", 1),
        (f"WITH events AS (SELECT * FROM {E}) SELECT * FROM events", 1),
        (f"SELECT (SELECT max(v) FROM {E}) AS m", 1),
        (f"SELECT region FROM {U} WHERE region IN (SELECT region FROM {E})", 1),
        (
            f"SELECT region FROM {U} u WHERE EXISTS (SELECT 1 FROM {E} e WHERE e.region = u.region)",
            1,
        ),
        (f"SELECT * FROM {U} u LEFT JOIN {E} e ON u.region = e.region", 1),
        (f'SELECT id FROM "MEMORY"."Default"."EVENTS"', 1),
        (f"SELECT id FROM {E} -- {E}\n /* WHERE 1=1 */", 1),
        (f"SELECT memory.default.events.id FROM {E}", 1),
    ],
)
def test_every_read_of_a_restricted_table_is_filtered(sql, reads):
    assert _events_reads_are_all_fenced(rewrite(sql, north_policy()).sql) == reads


def test_the_tables_read_are_reported():
    result = rewrite(f"SELECT 1 FROM {E} e JOIN {U} u ON true", north_policy())
    assert result.tables == {name("events"), name("units")}
    assert result.filtered


def test_an_unrestricted_table_is_left_as_it_is():
    result = rewrite(f"SELECT region FROM {U} WHERE region <> 'x'", north_policy())
    assert result.sql == f"SELECT region FROM {U} WHERE region <> 'x'"
    assert not result.filtered


def test_validate_keeps_its_prefix_and_is_filtered():
    result = rewrite(f"EXPLAIN (TYPE VALIDATE) SELECT id FROM {E}", north_policy())
    assert result.sql.startswith("EXPLAIN (TYPE VALIDATE) SELECT")
    assert _events_reads_are_all_fenced(result.query) == 1


def test_describe_is_allowed_only_for_a_permitted_table():
    assert rewrite(f"DESCRIBE {E}", north_policy()).query is None
    with pytest.raises(Refused):
        rewrite("DESCRIBE memory.default.secret", north_policy())


def test_filter_values_are_literals_not_sql():
    policy = AccessPolicy(
        "a", {name("t"): TableRule((ValuesFilter("region", ("x' OR '1'='1",)),))}
    )
    assert "'x'' OR ''1''=''1'" in rewrite("SELECT * FROM memory.default.t", policy).sql


def test_no_values_means_no_rows():
    policy = AccessPolicy("a", {name("t"): TableRule((ValuesFilter("region", ()),))})
    assert "WHERE FALSE" in rewrite("SELECT * FROM memory.default.t", policy).sql


@pytest.mark.parametrize(
    "sql",
    [
        # tables without a rule, however they are named
        "SELECT * FROM memory.default.secret",
        "SELECT * FROM memory.information_schema.columns",
        "SELECT * FROM system.runtime.queries",
        'SELECT * FROM memory.default."events$partitions"',
        "SELECT * FROM memory.default.events, memory.default.secret",
        # names Trino would resolve with a default catalog or schema
        "SELECT * FROM events",
        "SELECT * FROM default.events",
        "WITH x AS (SELECT 1) SELECT * FROM y",
        "WITH a AS (SELECT * FROM b), b AS (SELECT 1) SELECT * FROM a",
        "WITH events AS (SELECT * FROM events) SELECT * FROM events",
        "SELECT * FROM (WITH z AS (SELECT 1) SELECT * FROM z) q, z",
        # other ways to read, write or leak
        "SELECT * FROM TABLE(memory.system.query(query => 'SELECT 1'))",
        "TABLE memory.default.events",
        "SELECT * FROM (TABLE memory.default.events)",
        "SELECT * FROM (memory.default.events JOIN memory.default.units ON true)",
        "SELECT * FROM memory.default.events TABLESAMPLE BERNOULLI (50)",
        "SELECT * FROM memory.default.events FOR TIMESTAMP AS OF TIMESTAMP '2020-01-01'",
        "SELECT fail(region) FROM memory.default.events",
        "WITH RECURSIVE t(n) AS (SELECT 1) SELECT * FROM t",
        "SHOW STATS FOR memory.default.events",
        "SHOW TABLES FROM memory.default",
        "EXPLAIN SELECT 1",
        "EXPLAIN ANALYZE SELECT * FROM memory.default.events",
        "INSERT INTO memory.default.events SELECT * FROM memory.default.events",
        "DELETE FROM memory.default.events",
        "SELECT 1; SELECT * FROM memory.default.events",
        "",
        "not sql at all (",
    ],
)
def test_refused(sql):
    with pytest.raises(Refused):
        rewrite(sql, north_policy())


def test_a_principal_with_no_rules_can_read_nothing():
    with pytest.raises(Refused):
        rewrite(f"SELECT * FROM {U}", AccessPolicy("nobody", {}))


def test_table_names_ignore_case():
    assert TableName("A", "B", "C") == TableName("a", "b", "c")


def test_no_bare_name_the_caller_chose_reaches_trino():
    """CTEs are renamed, so a disagreement about what is a CTE ends in "table not found", never in a real table."""
    sql = rewrite(
        f"WITH events AS (SELECT id FROM {E}), b AS (SELECT * FROM events) SELECT events.id FROM events, b",
        north_policy(),
    ).sql
    tree = sqlglot.parse_one(sql, read="trino")
    bare = {t.name for t in tree.find_all(exp.Table) if not t.db}
    assert bare and all(n.startswith("__rls") for n in bare), sql


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT * FROM {U} AS __rls_t",
        f"WITH __rls_cte_0 AS (SELECT 1) SELECT * FROM __rls_cte_0",
        f"SELECT memory.system.anything(region) FROM {U}",
    ],
)
def test_reserved_names_and_catalog_functions_are_refused(sql):
    with pytest.raises(Refused):
        rewrite(sql, north_policy())
