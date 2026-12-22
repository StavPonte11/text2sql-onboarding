"""
Aggregations, joins, subqueries and awkward data: every answer must equal the same query run over a copy of the
data that holds only the permitted rows. The copy is made by hand-listed ids, not by the code under test.

    RLS_TRINO_PORT=58080 uv run pytest tests/row_security
"""

import os

import pytest
import trino

from agent.row_security import RowSecurity, acting_as, disable, enable
from agent.row_security.policy import (
    AccessPolicy,
    AreaFilter,
    TableName,
    TableRule,
    ValuesFilter,
)
from agent.utils.query_result import run_query
from core import trino as core_trino
from core.config import settings

pytestmark = [
    pytest.mark.real_e2e,
    pytest.mark.skipif(
        not os.getenv("RLS_TRINO_PORT"), reason="set RLS_TRINO_PORT to a running Trino"
    ),
]

# two areas that overlap (x 2..3), the second with a hole
AREA_A = "POLYGON((0 0, 3 0, 3 3, 0 3, 0 0))"
AREA_B = "POLYGON((2 0, 8 0, 8 8, 2 8, 2 0), (4 4, 6 4, 6 6, 4 6, 4 4))"

# id, unit, lon, lat, severity, tags
EVENTS = """
    (1, 'alpha', 1.0, 1.0, 5, ARRAY['a','b']),   (2, 'alpha', 2.5, 1.0, 3, ARRAY['a']),
    (3, 'bravo', 7.0, 7.0, 4, ARRAY['c']),       (4, 'bravo', 5.0, 5.0, 5, ARRAY['hole']),
    (5, 'alpha', 3.0, 9.0, 1, ARRAY['outside']), (6, NULL, 1.0, 2.0, 2, ARRAY['nounit']),
    (7, 'alpha', CAST(NULL AS double), 1.0, 5, ARRAY['nolon']),
    (8, 'alpha', 0.0, 1.0, 5, ARRAY['onedge']),  (9, 'צפון', 1.5, 1.5, 3, ARRAY['he']),
    (10, 'Alpha', 1.2, 1.2, 3, ARRAY['case']),   (11, 'o''brien', 1.3, 1.3, 2, ARRAY['quote'])
"""
# 1,2,9,10,11,6 are inside A; 2,3 inside B (4 is in B's hole). 5 outside, 7 has no location, 8 is on A's edge.
IN_AREA = (1, 2, 3, 6, 9, 10, 11)
# notes about events; note 30 belongs to hidden event 5. reports are restricted by unit.
NOTES = "(10, 1, 'seen'), (20, 3, 'seen too'), (30, 5, 'about a hidden event'), (40, 99, 'orphan')"
REPORTS = "(1, 'alpha', 10), (3, 'bravo', 20), (5, 'alpha', 30), (NULL, 'alpha', 40), (2, 'צפון', 50), (2, 'o''brien', 60)"
UNITS = "('alpha'), ('bravo'), ('charlie')"
ALLOWED_UNITS = ("alpha", "צפון", "o'brien")


def admin(sql):
    cur = trino.dbapi.connect(
        host="localhost", port=int(os.environ["RLS_TRINO_PORT"]), user="admin"
    ).cursor()
    cur.execute(sql)
    return cur.fetchall()


def table(schema, name, columns, values, where="true"):
    admin(f"DROP TABLE IF EXISTS memory.{schema}.{name}")
    admin(
        f"CREATE TABLE memory.{schema}.{name} AS SELECT * FROM (VALUES {values}) t({columns}) WHERE {where}"
    )


@pytest.fixture(scope="module", autouse=True)
def data():
    for schema in ("shapes", "shapes_ok"):
        admin(f"CREATE SCHEMA IF NOT EXISTS memory.{schema}")
    units = ", ".join("'" + u.replace("'", "''") + "'" for u in ALLOWED_UNITS)
    for schema, events_where, reports_where in (
        ("shapes", "true", "true"),
        ("shapes_ok", f"id IN {IN_AREA}", f"unit IN ({units})"),
    ):
        table(
            schema, "events", "id, unit, lon, lat, severity, tags", EVENTS, events_where
        )
        table(schema, "notes", "note_id, event_id, body", NOTES)
        table(schema, "reports", "event_id, unit, amount", REPORTS, reports_where)
        table(schema, "units", "unit", UNITS)


def shapes(name):
    return TableName("memory", "shapes", name)


class Provider:
    def policy_for(self, principal):
        return AccessPolicy(
            principal,
            {
                shapes("events"): TableRule(
                    (AreaFilter((AREA_A, AREA_B), lon_column="lon", lat_column="lat"),)
                ),
                shapes("reports"): TableRule((ValuesFilter("unit", ALLOWED_UNITS),)),
                shapes("notes"): TableRule(),
                shapes("units"): TableRule(),
            },
        )


@pytest.fixture
def enforced(monkeypatch):
    for key, value in {
        "TRINO_ENABLED": True,
        "TRINO_HOST": "localhost",
        "TRINO_PORT": int(os.environ["RLS_TRINO_PORT"]),
        "TRINO_HTTP_SCHEME": "http",
        "TRINO_PASSWORD": "",
        "TRINO_CERT_PATH": None,
        "TRINO_KEY_PATH": None,
        "TRINO_CATALOG": "memory",
        "TRINO_SCHEMA": "shapes",
        "TRINO_USER": "shapes-test",
    }.items():
        monkeypatch.setattr(settings, key, value)
    core_trino._drop_reusable_connection()
    enable(RowSecurity(Provider()))
    yield
    disable()
    core_trino._drop_reusable_connection()


E, N, R, U = (f"memory.shapes.{t}" for t in ("events", "notes", "reports", "units"))

SHAPES = {
    # aggregations
    "count": f"SELECT count(*), count(unit), count(DISTINCT unit), count(lon) FROM {E}",
    "sum avg min max": f"SELECT sum(severity), avg(severity), min(id), max(id) FROM {E}",
    "group having": f"SELECT unit, count(*) FROM {E} GROUP BY unit HAVING count(*) > 1 ORDER BY 1",
    "rollup": f"SELECT unit, severity, count(*) FROM {E} GROUP BY ROLLUP (unit, severity) ORDER BY 1, 2, 3",
    "cube": f"SELECT unit, severity, count(*) FROM {E} GROUP BY CUBE (unit, severity) ORDER BY 1, 2, 3",
    "grouping sets": f"SELECT unit, severity, count(*) FROM {E} GROUP BY GROUPING SETS ((unit), (severity)) ORDER BY 1, 2, 3",
    "filter clause": f"SELECT count(*) FILTER (WHERE severity > 2), count_if(unit = 'alpha') FROM {E}",
    "share of total": f"SELECT unit, count(*) * 1.0 / sum(count(*)) OVER () FROM {E} GROUP BY unit ORDER BY 1",
    "window rank": f"SELECT id, rank() OVER (ORDER BY severity DESC), lag(id) OVER (ORDER BY id) FROM {E} ORDER BY id",
    "partition": f"SELECT id, sum(severity) OVER (PARTITION BY unit ORDER BY id) FROM {E} ORDER BY id",
    "array_agg": f"SELECT array_agg(id ORDER BY id), listagg(CAST(id AS varchar), ',') WITHIN GROUP (ORDER BY id) FROM {E}",
    "percentile": f"SELECT max_by(id, severity * 100 + id), arbitrary(1) FROM {E}",
    "aggregate of nothing": f"SELECT count(*), sum(severity) FROM {E} WHERE id = 5",
    "distinct on restricted": f"SELECT DISTINCT unit FROM {E} ORDER BY 1",
    "top n": f"SELECT id FROM {E} ORDER BY severity DESC, id LIMIT 3",
    "offset": f"SELECT id FROM {E} ORDER BY id OFFSET 2 LIMIT 2",
    "fetch with ties": f"SELECT id, severity FROM {E} ORDER BY severity DESC FETCH FIRST 1 ROWS WITH TIES",
    # joins
    "inner restricted+restricted": f"SELECT e.id, r.amount FROM {E} e JOIN {R} r ON e.id = r.event_id ORDER BY 1, 2",
    "left": f"SELECT e.id, r.amount FROM {E} e LEFT JOIN {R} r ON e.id = r.event_id ORDER BY 1, 2",
    "right": f"SELECT e.id, r.amount FROM {E} e RIGHT JOIN {R} r ON e.id = r.event_id ORDER BY 1, 2",
    "full": f"SELECT e.id, r.event_id, r.amount FROM {E} e FULL JOIN {R} r ON e.id = r.event_id ORDER BY 1, 2, 3",
    "cross": f"SELECT count(*) FROM {E} CROSS JOIN {R}",
    "comma join": f"SELECT count(*) FROM {E} e, {R} r WHERE e.id = r.event_id",
    "self": f"SELECT a.id, b.id FROM {E} a JOIN {E} b ON a.unit = b.unit AND a.id < b.id ORDER BY 1, 2",
    "using": f"SELECT unit, count(*) FROM {E} JOIN {R} USING (unit) GROUP BY unit ORDER BY 1",
    "three tables": f"SELECT u.unit, count(DISTINCT e.id), sum(r.amount) FROM {U} u LEFT JOIN {E} e ON e.unit = u.unit "
    f"LEFT JOIN {R} r ON r.unit = u.unit GROUP BY u.unit ORDER BY 1",
    "filter in ON": f"SELECT u.unit, count(e.id) FROM {U} u LEFT JOIN {E} e ON e.unit = u.unit AND e.severity > 4 "
    "GROUP BY 1 ORDER BY 1",
    "child rows of hidden parents": f"SELECT n.note_id, e.id FROM {N} n LEFT JOIN {E} e ON e.id = n.event_id ORDER BY 1",
    "join a subquery": f"SELECT e.id, t.total FROM {E} e JOIN (SELECT event_id, sum(amount) total FROM {R} GROUP BY 1) t "
    "ON t.event_id = e.id ORDER BY 1",
    "parenthesised relations": f"SELECT count(*) FROM {E} e JOIN (SELECT * FROM {R}) r ON true",
    # semi and anti joins
    "exists": f"SELECT unit FROM {U} u WHERE EXISTS (SELECT 1 FROM {E} e WHERE e.unit = u.unit) ORDER BY 1",
    "not exists": f"SELECT unit FROM {U} u WHERE NOT EXISTS (SELECT 1 FROM {E} e WHERE e.unit = u.unit) ORDER BY 1",
    "in": f"SELECT id FROM {E} WHERE id IN (SELECT event_id FROM {R}) ORDER BY 1",
    "not in with null": f"SELECT id FROM {E} WHERE id NOT IN (SELECT event_id FROM {R}) ORDER BY 1",
    "quantified": f"SELECT id FROM {E} WHERE severity >= ALL (SELECT severity FROM {E}) ORDER BY 1",
    # subqueries, set operations, CTEs
    "correlated scalar": f"SELECT u.unit, (SELECT count(*) FROM {E} e WHERE e.unit = u.unit) FROM {U} u ORDER BY 1",
    "scalar in where": f"SELECT id FROM {E} WHERE severity > (SELECT avg(severity) FROM {E}) ORDER BY 1",
    "union": f"SELECT unit FROM {E} UNION SELECT unit FROM {R} ORDER BY 1",
    "intersect": f"SELECT id FROM {E} INTERSECT SELECT event_id FROM {R} ORDER BY 1",
    "except hidden": f"SELECT event_id FROM {N} EXCEPT SELECT id FROM {E} ORDER BY 1",
    "cte used twice": f"WITH x AS (SELECT * FROM {E}) SELECT a.id FROM x a JOIN x b ON a.id = b.id ORDER BY 1",
    "cte chain": f"WITH a AS (SELECT * FROM {E}), b AS (SELECT unit, count(*) n FROM a GROUP BY 1) SELECT * FROM b ORDER BY 1",
    "cte named like a table": f"WITH events AS (SELECT * FROM {R}) SELECT count(*), sum(amount) FROM events",
    "cte inside subquery": f"SELECT (WITH y AS (SELECT * FROM {E}) SELECT count(*) FROM y) AS n",
    "shadowed cte": f"WITH t AS (SELECT * FROM {E}) SELECT * FROM (WITH t AS (SELECT * FROM {R}) SELECT count(*) c FROM t) q",
    "nested five deep": f"SELECT * FROM (SELECT * FROM (SELECT * FROM (SELECT * FROM (SELECT id FROM {E}) a) b) c) d ORDER BY 1",
    # syntax that could slip past a rewriter
    "unnest column": f"SELECT e.id, t.tag FROM {E} e CROSS JOIN UNNEST(e.tags) AS t(tag) ORDER BY 1, 2",
    "lambda": f"SELECT id, transform(tags, x -> upper(x)) FROM {E} ORDER BY 1",
    "column aliases": f"SELECT k, u FROM {E} AS z (k, u, x, y, s, t) ORDER BY 1",
    "star of alias": f"SELECT e.* FROM {E} e ORDER BY id",
    "star of full name": f"SELECT memory.shapes.events.* FROM {E} ORDER BY 1",
    "quoted and mixed case": 'SELECT "ID" FROM "Memory"."Shapes"."Events" ORDER BY 1',
    "comment trick": f"SELECT id FROM {E} WHERE 1=1 --\n OR 1=1 /* */ ORDER BY 1",
    "string that looks like sql": f"SELECT id, 'FROM reports WHERE 1=1; DROP TABLE x --' FROM {E} ORDER BY 1",
    "schema.table.column": f"SELECT shapes.events.id FROM {E} ORDER BY 1",
    "schema.table.star": f"SELECT shapes.events.* FROM {E} ORDER BY 1",
    "full name in where and group": f"SELECT memory.shapes.events.unit, count(*) FROM {E} WHERE memory.shapes.events.id > 0 "
    "GROUP BY memory.shapes.events.unit ORDER BY 1",
    "both tables by full name": f"SELECT memory.shapes.events.id, memory.shapes.reports.amount FROM {E} JOIN {R} "
    "ON memory.shapes.events.id = memory.shapes.reports.event_id ORDER BY 1, 2",
    "bare table name as qualifier": f"SELECT events.id FROM {E} ORDER BY events.id",
    "alias equal to another table": f"SELECT reports.id FROM {E} AS reports ORDER BY 1",
    "lateral": f"SELECT u.unit, l.n FROM {U} u CROSS JOIN LATERAL (SELECT count(*) n FROM {E} e WHERE e.unit = u.unit) l ORDER BY 1",
    "lateral comma": f"SELECT u.unit, l.id FROM {U} u, LATERAL (SELECT id FROM {E} e WHERE e.unit = u.unit) l ORDER BY 1, 2",
    "unnest with ordinality": f"SELECT e.id, t.tag, t.n FROM {E} e, UNNEST(e.tags) WITH ORDINALITY t(tag, n) ORDER BY 1, 3",
    "window frame": f"SELECT id, sum(severity) OVER (ORDER BY id ROWS BETWEEN 1 PRECEDING AND CURRENT ROW) FROM {E} ORDER BY id",
    "named window": f"SELECT id, sum(severity) OVER w FROM {E} WINDOW w AS (ORDER BY id) ORDER BY id",
    "leading comment": f"/* report */ -- x\n SELECT count(*) FROM {E}",
    "cte with column list": f"WITH x(a, b) AS (SELECT id, unit FROM {E}) SELECT x.a, b FROM x ORDER BY 1",
    "quoted cte": f'WITH "My Rows" AS (SELECT id FROM {E}) SELECT * FROM "my rows" ORDER BY 1',
    "hebrew literal": f"SELECT id FROM {E} WHERE unit = 'צפון' ORDER BY 1",
    "hebrew alias": f'SELECT count(*) AS "מספר אירועים" FROM {E} AS "אירועים"',
    "regex and like": f"SELECT id FROM {E} WHERE unit LIKE 'a%' OR regexp_like(unit, '^b') ORDER BY 1",
    "case coalesce try": f"SELECT id, CASE WHEN severity > 3 THEN 'high' ELSE coalesce(unit, '-') END, TRY_CAST(unit AS integer) FROM {E} ORDER BY 1",
    "array functions": f"SELECT id, cardinality(tags), tags[1], contains(tags, 'a'), reduce(tags, '', (s, x) -> s || x, s -> s) FROM {E} ORDER BY 1",
    "row and map": f"SELECT r.a, m['k'] FROM (SELECT CAST(ROW(id, unit) AS ROW(a integer, b varchar)) r, MAP(ARRAY['k'], ARRAY[id]) m FROM {E}) ORDER BY 1",
    "date and interval": f"SELECT DATE '2026-01-01' + INTERVAL '1' DAY * severity, EXTRACT(YEAR FROM current_date) > 2000 FROM {E} ORDER BY 1",
    "geo function on restricted": f"SELECT id, ST_AsText(ST_Point(lon, lat)) FROM {E} ORDER BY 1",
    "distance": f"SELECT id FROM {E} WHERE ST_Distance(ST_Point(lon, lat), ST_Point(0, 0)) < 3 ORDER BY 1",
    "group by ordinal and expr": f"SELECT upper(unit), severity % 2, count(*) FROM {E} GROUP BY 1, severity % 2 ORDER BY 1, 2",
    "values join": f"SELECT v.x, e.id FROM (VALUES 1, 5) v(x) LEFT JOIN {E} e ON e.id = v.x ORDER BY 1",
}


@pytest.mark.parametrize("sql", SHAPES.values(), ids=SHAPES.keys())
def test_answer_equals_the_query_over_permitted_rows_only(enforced, sql):
    with acting_as("u"):
        got = run_query(sql, keep_rows=1000)
    assert got.success, f"{got.error_name}: {got.trino_message or got.error_message}"
    expected = admin(
        sql.replace("shapes.", "shapes_ok.").replace('"Shapes"', '"shapes_ok"')
    )
    assert got.rows == [list(r) for r in expected]


def test_the_copy_really_differs_from_the_data():
    """Guards the comparison above: if nothing were hidden it would prove nothing."""
    assert admin("SELECT count(*) FROM memory.shapes.events") != admin(
        "SELECT count(*) FROM memory.shapes_ok.events"
    )
    assert [
        r[0] for r in admin("SELECT id FROM memory.shapes_ok.events ORDER BY 1")
    ] == list(IN_AREA)


def test_a_table_with_its_own_rule_does_not_inherit_the_parent_rule(enforced):
    """By design, and a trap: notes has no row rule, so notes about a hidden event are readable."""
    with acting_as("u"):
        assert run_query(f"SELECT body FROM {N} WHERE event_id = 5").rows == [
            ["about a hidden event"]
        ]


def test_a_trailing_semicolon_is_accepted_and_still_filtered(enforced):
    with acting_as("u"):
        assert run_query(f"SELECT count(*) FROM {E};").rows == [[len(IN_AREA)]]
