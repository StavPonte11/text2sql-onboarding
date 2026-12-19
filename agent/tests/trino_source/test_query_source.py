"""Queries sent by the agent process carry Trino's `source` = "jarvis"; other processes are unchanged."""

import subprocess
import sys
from pathlib import Path

import trino

import agent  # noqa: F401  (importing the agent package declares the process's query source)
from core import trino as core_trino

_SRC = Path(__file__).resolve().parents[2] / "src"


def test_agent_connections_carry_the_jarvis_source() -> None:
    assert core_trino.get_trino_connection().source == "jarvis"


def test_connections_with_overrides_keep_the_source() -> None:
    conn = core_trino.get_trino_connection(
        catalog="tpch", schema="tiny", session_properties={"query_max_run_time": "5s"}
    )
    assert conn.source == "jarvis"


def test_the_reused_connection_carries_the_source() -> None:
    core_trino._drop_reusable_connection()
    try:
        assert core_trino._reusable_connection().source == "jarvis"
    finally:
        core_trino._drop_reusable_connection()


def test_a_process_that_does_not_load_the_agent_is_unmarked() -> None:
    """The backend and the worker share core.trino: their queries keep the client's default source."""
    code = "from core.trino import get_trino_connection; print(get_trino_connection().source)"
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        cwd=_SRC,
    )
    assert out.stdout.strip() == trino.constants.DEFAULT_SOURCE


def test_every_agent_entry_package_declares_the_source() -> None:
    """The deep agent imports the agent package, so its CLI and its service are marked too."""
    code = "import deep_agent.tools.sql; from core.trino import get_trino_connection as c; print(c().source)"
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        cwd=_SRC,
    )
    assert out.stdout.strip().splitlines()[-1] == "jarvis"
