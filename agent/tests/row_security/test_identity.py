"""Who a request is for: only a caller that proves it is a trusted service can name the user, and nothing else can."""

import asyncio
import json

import pytest

from agent.row_security import RowSecurity, acting_as, disable, enable
from agent.row_security.identity import (
    SECRET_HEADER,
    USER_HEADER,
    verified_caller,
    verified_principal,
)
from agent.row_security.guard import _principal

SECRET = "s3cret-shared-with-llm-core"


def headers(secret=SECRET, user="maya"):
    h = {}
    if secret is not None:
        h[SECRET_HEADER] = secret
    if user is not None:
        h[USER_HEADER] = user
    return h


def test_the_user_is_the_one_a_trusted_service_names():
    assert verified_principal(headers(), SECRET) == "maya"


@pytest.mark.parametrize(
    ("h", "secret"),
    [
        (headers(secret=None), SECRET),  # a user header with no proof
        (headers(secret="wrong"), SECRET),  # a wrong proof
        (headers(user=None), SECRET),  # proof, but no user
        (headers(user="   "), SECRET),  # an empty user
        (headers(), None),  # no secret configured: nobody can prove anything
        (headers(), ""),
        (None, SECRET),  # no HTTP request at all (stdio)
        ({}, SECRET),
    ],
)
def test_no_verified_user_otherwise(h, secret):
    assert verified_principal(h, secret) is None


def test_the_header_names_are_case_insensitive_like_http():
    assert (
        verified_principal(
            {"X-Jeen-MCP-Service-Secret": SECRET, "X-JEEN-USER-ID": "noa"}, SECRET
        )
        == "noa"
    )


# ── the tool wrapper ─────────────────────────────────────────────────────────


@pytest.fixture
def on():
    enable(RowSecurity(provider=None))
    yield
    disable()


async def tool(question, user_id=None):
    """Stands in for a tool: reports who it ran as, also from a thread and a task, like LangGraph's workers."""
    in_thread = await asyncio.to_thread(_principal.get)
    in_task = await asyncio.create_task(asyncio.sleep(0, _principal.get()))
    return json.dumps(
        {
            "as": _principal.get(),
            "thread": in_thread,
            "task": in_task,
            "asked": question,
        }
    )


def wrapped(h, secret=SECRET):
    return verified_caller(tool, lambda: h, lambda: secret)


@pytest.mark.asyncio
async def test_the_tool_runs_as_the_verified_user_in_threads_and_tasks_too(on):
    out = json.loads(await wrapped(headers())("q"))
    assert out["as"] == out["thread"] == out["task"] == "maya"


@pytest.mark.asyncio
async def test_a_user_id_argument_never_names_the_user(on):
    out = json.loads(await wrapped(headers(user="maya"))("q", user_id="gil"))
    assert out["as"] == "maya"


@pytest.mark.asyncio
async def test_without_a_verified_user_the_tool_does_not_run(on):
    for h in (headers(secret=None), headers(secret="wrong"), None):
        out = json.loads(await wrapped(h)("q", user_id="gil"))
        assert "error" in out and "as" not in out


@pytest.mark.asyncio
async def test_the_user_does_not_leak_into_the_next_request(on):
    await wrapped(headers())("q")
    assert _principal.get() is None


@pytest.mark.asyncio
async def test_while_row_security_is_off_the_tool_runs_as_before():
    out = json.loads(await wrapped(None)("q"))
    assert out["as"] is None
