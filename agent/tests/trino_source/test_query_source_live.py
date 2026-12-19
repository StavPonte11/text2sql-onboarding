"""
The marker against a real Trino: what system.runtime.queries records for each agent execution path.

    docker run --rm -p 58080:8080 trinodb/trino:443
    TRINO_E2E_PORT=58080 uv run pytest tests/trino_source
"""

import json
import os
import uuid

import pytest
import trino

import agent  # noqa: F401
from agent.config import settings as agent_settings
from agent.utils.query_result import run_query
from core import trino as core_trino
from core.config import settings
from deep_agent.tools.sql import (
    execute_trino_query,
    get_column_distinct_values,
    get_sample_rows,
    validate_sql,
)

pytestmark = [
    pytest.mark.real_e2e,
    pytest.mark.skipif(
        not os.getenv("TRINO_E2E_PORT"), reason="set TRINO_E2E_PORT to a running Trino"
    ),
]


@pytest.fixture(autouse=True)
def live_trino(monkeypatch):
    for name, value in {
        "TRINO_ENABLED": True,
        "TRINO_HOST": "localhost",
        "TRINO_PORT": int(os.environ["TRINO_E2E_PORT"]),
        "TRINO_HTTP_SCHEME": "http",
        "TRINO_PASSWORD": "",
        "TRINO_CERT_PATH": None,
        "TRINO_KEY_PATH": None,
        "TRINO_CATALOG": "tpch",
        "TRINO_SCHEMA": "tiny",
        "TRINO_USER": "agent-test",
    }.items():
        monkeypatch.setattr(settings, name, value)
    # Fixed row limits (a local .env may change them): they decide whether a count query follows.
    for name, value in {
        "RESULT_MAX_ROWS": 1000,
        "CONTEXT_MAX_ROWS": 50,
        "ROW_COUNT_LIMIT": 100_000,
    }.items():
        monkeypatch.setattr(agent_settings, name, value)
    core_trino._drop_reusable_connection()
    yield
    core_trino._drop_reusable_connection()


def _manual_connection():
    """A client that isn't the agent: plain trino.dbapi, as a person's tool would connect."""
    return trino.dbapi.connect(
        host="localhost", port=int(os.environ["TRINO_E2E_PORT"]), user="someone"
    )


def _history(tag: str) -> list[tuple[str, str, str]]:
    """(source, state, sql) of every query Trino recorded whose text contains `tag`."""
    cur = _manual_connection().cursor()
    cur.execute(
        "SELECT source, state, query FROM system.runtime.queries "
        f"WHERE strpos(query, '{tag}') > 0 AND strpos(query, 'system.runtime') = 0"
    )
    return [tuple(row) for row in cur.fetchall()]


def _tag() -> str:
    return f"t{uuid.uuid4().hex[:10]}"


@pytest.mark.parametrize(
    "template",
    [
        "SELECT '{tag}' AS c",
        "-- leading comment\nSELECT '{tag}' AS c /* trailing comment */",
        "WITH a AS (SELECT '{tag}' AS c) SELECT * FROM a",
        "SELECT '{tag}' AS c UNION ALL SELECT name FROM nation",
        "SELECT n.name, r.name, '{tag}' AS c FROM nation n JOIN region r USING (regionkey) ORDER BY 1 LIMIT 3",
    ],
)
def test_the_query_is_recorded_as_jarvis_and_its_text_is_unchanged(template) -> None:
    tag = _tag()
    sql = template.format(tag=tag)
    assert run_query(sql, reuse_connection=True).success
    assert [(source, text) for source, _, text in _history(tag)] == [("jarvis", sql)]


def test_the_row_count_query_is_marked_too() -> None:
    tag = _tag()
    result = run_query(f"SELECT '{tag}' AS c FROM orders", keep_rows=2)
    assert result.total_rows > 2
    history = _history(tag)
    assert len(history) == 2  # the query and its count
    assert {source for source, _, _ in history} == {"jarvis"}


def test_a_failed_query_is_marked() -> None:
    tag = _tag()
    assert not run_query(
        f"SELECT '{tag}', no_such_column FROM nation", reuse_connection=True
    ).success
    assert [(source, state) for source, state, _ in _history(tag)] == [
        ("jarvis", "FAILED")
    ]
    after = (
        _tag()
    )  # the reused connection is dropped on failure: the next one is marked as well
    assert run_query(f"SELECT '{after}'", reuse_connection=True).success
    assert [source for source, _, _ in _history(after)] == ["jarvis"]


def test_the_deep_agent_query_and_validation_tools_are_marked() -> None:
    tag = _tag()
    assert json.loads(validate_sql.invoke({"sql": f"SELECT '{tag}'"}))["ok"]
    execute_trino_query.invoke({"sql": f"SELECT '{tag}' AS c"})
    history = _history(tag)
    assert len(history) == 2
    assert {source for source, _, _ in history} == {"jarvis"}


def test_the_deep_agent_exploration_tools_are_marked(monkeypatch) -> None:
    user = _tag()  # these tools build their own SQL, so their queries are found by a user of their own
    monkeypatch.setattr(settings, "TRINO_USER", user)
    core_trino._drop_reusable_connection()
    assert json.loads(get_sample_rows.invoke({"table_name": "tpch.tiny.region"}))["ok"]
    assert json.loads(
        get_column_distinct_values.invoke(
            {"table_name": "tpch.tiny.region", "column_name": "name"}
        )
    )["ok"]
    cur = _manual_connection().cursor()
    cur.execute(
        f"""SELECT source FROM system.runtime.queries WHERE "user" = '{user}'"""
    )
    sources = [row[0] for row in cur.fetchall()]
    assert len(sources) >= 2
    assert set(sources) == {"jarvis"}


def test_a_manual_query_is_not_marked() -> None:
    tag = _tag()
    cur = _manual_connection().cursor()
    cur.execute(f"SELECT '{tag}'")
    cur.fetchall()
    assert [source for source, _, _ in _history(tag)] == [
        trino.constants.DEFAULT_SOURCE
    ]
