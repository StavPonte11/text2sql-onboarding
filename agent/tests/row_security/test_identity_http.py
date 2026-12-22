"""The same wrapper behind a real MCP server over HTTP: the headers a client sends are what the tool sees."""

import asyncio
import json
import socket
import threading
import time

import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.server.fastmcp import FastMCP

from agent.row_security import RowSecurity, disable, enable
from agent.row_security.guard import _principal
from agent.row_security.identity import SECRET_HEADER, USER_HEADER, verified_caller

SECRET = "shared-secret"
server = FastMCP("t")


def _headers():
    try:
        return server.get_context().request_context.request.headers
    except Exception:
        return None


@server.tool()
@(lambda tool: verified_caller(tool, _headers, lambda: SECRET))
async def who(user_id: str | None = None) -> str:
    return json.dumps({"as": _principal.get()})


@pytest.fixture(scope="module")
def url():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    config = uvicorn.Config(
        server.streamable_http_app(), host="127.0.0.1", port=port, log_level="error"
    )
    srv = uvicorn.Server(config)
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    while not srv.started:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/mcp"
    srv.should_exit = True
    thread.join(5)


@pytest.fixture
def on():
    enable(RowSecurity(provider=None))
    yield
    disable()


def call(url, headers, **arguments):
    async def go():
        async with streamablehttp_client(url, headers=headers) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool("who", arguments)
                return result.content[0].text

    return asyncio.run(go())


def test_a_trusted_service_names_the_user(url, on):
    assert (
        json.loads(call(url, {SECRET_HEADER: SECRET, USER_HEADER: "maya"}))["as"]
        == "maya"
    )


def test_a_user_header_without_the_secret_is_refused(url, on):
    assert "error" in json.loads(call(url, {USER_HEADER: "gil"}, user_id="gil"))


def test_a_wrong_secret_is_refused(url, on):
    assert "error" in json.loads(call(url, {SECRET_HEADER: "nope", USER_HEADER: "gil"}))
