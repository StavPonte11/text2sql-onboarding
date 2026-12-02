import pytest

from agent.utils import sql_guard
from agent.utils.sql_guard import GuardError, distinct_values_sql, prepare, sample_rows_sql


@pytest.mark.parametrize("sql", [
    "INSERT INTO t VALUES (1)",
    "UPDATE t SET a = 1",
    "DELETE FROM t",
    "MERGE INTO t USING s ON t.id = s.id WHEN MATCHED THEN DELETE",
    "DROP TABLE t",
    "CREATE TABLE x AS SELECT * FROM t",
    "ALTER TABLE t ADD COLUMN c int",
    "CALL system.sync_partition_metadata('a', 'b', 'FULL')",
    "GRANT SELECT ON t TO u",
    "SET SESSION query_max_run_time = '1h'",
    "SELECT 1; DROP TABLE t",
    "SELECT 1; SELECT 2",
    "SELECT * FROM TABLE(postgres.system.query(query => 'DELETE FROM t'))",
    "SELECT 1 -- note\n; DROP TABLE t",
    "SHOW TABLES -- note\n; DROP TABLE t",
    "",
    "   ",
])
def test_rejects_non_read_statements(sql):
    with pytest.raises(GuardError):
        prepare(sql)


@pytest.mark.parametrize("sql", [
    "SELECT * FROM t",
    "SELECT speed_limit FROM t",
    "SELECT * FROM t LIMIT 100000",
    "SELECT * FROM t LIMIT 5",
    "WITH a AS (SELECT * FROM t LIMIT 5) SELECT * FROM a JOIN b ON 1=1",
    "SELECT a FROM t UNION ALL SELECT a FROM u ORDER BY a",
    "SELECT a FROM t ORDER BY a FETCH FIRST 5 ROWS WITH TIES",
    "SELECT a -- pick a\nFROM t",
    "SELECT /* note */ a FROM t",
    "SELECT * FROM t WHERE code = 'a--b'",
])
def test_reads_run_exactly_as_written(sql):
    """No LIMIT is added or changed: row limits are applied when the rows are read (agent.utils.query_result)."""
    guarded = prepare(sql + ";")
    assert guarded.is_query
    assert guarded.sql == sql


@pytest.mark.parametrize("sql", ["SHOW TABLES FROM postgres.public", "DESCRIBE postgres.public.t",
                                 "SHOW TABLES FROM postgres.public -- note"])
def test_show_and_describe_are_allowed(sql):
    guarded = prepare(sql)
    assert not guarded.is_query
    assert guarded.sql == sql


@pytest.mark.parametrize("table, expected", [
    ('"postgres"."public"."my table"', '"postgres"."public"."my table"'),
    ('"postgres"."public"."שם טבלה"', '"postgres"."public"."שם טבלה"'),
    ("postgres.public.flights_table", "postgres.public.flights_table"),
    ("flights_table", "flights_table"),
])
def test_sample_rows_sql_keeps_valid_identifiers(table, expected):
    sql = sample_rows_sql(table, 5)
    assert sql == f"SELECT * FROM {expected} LIMIT 5"


@pytest.mark.parametrize("table", [
    "x; DROP TABLE y",
    '"a"."b"."c" UNION SELECT * FROM secrets',
    "t WHERE 1=1",
    "(SELECT 1)",
    "",
])
def test_sample_rows_sql_rejects_injection(table):
    with pytest.raises(GuardError):
        sample_rows_sql(table, 5)


@pytest.mark.parametrize("column, expected", [
    ("launch_country", '"launch_country"'),
    ('"שם עיר"', '"שם עיר"'),
    ("שם עיר", '"שם עיר"'),
    ('weird"name', '"weird""name"'),
])
def test_distinct_values_sql_quotes_columns(column, expected):
    sql = distinct_values_sql('"postgres"."public"."t"', column)
    assert sql == f'SELECT DISTINCT {expected} FROM "postgres"."public"."t"'
    sql_guard.parse_read_statement(sql)  # the generated SQL itself passes the guard


def test_distinct_values_column_injection_is_neutralised():
    sql = distinct_values_sql("t", "a FROM t; DROP TABLE t")
    # The whole input becomes one quoted identifier, never executable SQL.
    assert sql == 'SELECT DISTINCT "a FROM t; DROP TABLE t" FROM t'
    sql_guard.parse_read_statement(sql)
