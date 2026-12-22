"""
Our requests and parsing against the one description of Mirage we have: the WireMock mapping from
python-core-utils (fixtures/mirage-permissions.json). The mock only ever returns "digitalFilters": [], so this
proves the request is one Mirage's mock accepts and the answer is read right, NOT what real filters look like.
"""

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import pytest

from agent.row_security.mirage import (
    MiragePolicyProvider,
    MirageSettings,
    load_bindings,
)
from agent.row_security.policy import AuthorizationUnavailable, TableName, TableRule

MAPPING = json.loads(
    (Path(__file__).parent / "fixtures" / "mirage-permissions.json").read_text()
)
KEY = "0a1b2c3d-0000-4000-8000-123456789abc"
USER = "test@example.com"  # the only user the mock knows


def _matches(rule: dict, value: str | None) -> bool:
    if value is None:
        return False
    if "equalTo" in rule:
        return value == rule["equalTo"]
    return re.fullmatch(rule["matches"], value) is not None


def accepted_by_mock(path: str, query: dict, headers) -> list[str]:
    """What WireMock would find wrong with this request (empty = it would answer)."""
    request, problems = MAPPING["request"], []
    if not re.fullmatch(request["urlPathPattern"], path):
        problems.append(f"path {path}")
    for name, rule in request["headers"].items():
        if not _matches(rule, headers.get(name)):
            problems.append(f"header {name}")
    for name, rule in request["queryParameters"].items():
        if not _matches(rule, (query.get(name) or [None])[0]):
            problems.append(f"query {name}")
    return problems


@pytest.fixture
def mock_mirage():
    seen: list[list[str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlparse(self.path)
            problems = accepted_by_mock(
                unquote(url.path), parse_qs(url.query), self.headers
            )
            seen.append(problems)
            if problems:  # WireMock's answer when no mapping matches
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps(MAPPING["response"]["jsonBody"]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", seen
    server.shutdown()


def provider(url: str, bindings: list[dict]) -> MiragePolicyProvider:
    return MiragePolicyProvider(
        MirageSettings(base_url=url, api_key=KEY, cache_ttl_s=0),
        load_bindings(bindings),
    )


BATTERIES = {"entity": "Batteries", "table": "memory.default.batteries"}
DAVID = {"entity": "DavidBatteries", "table": "memory.default.david_batteries"}


def test_our_request_is_one_the_mock_accepts(mock_mirage):
    url, seen = mock_mirage
    provider(url, [{**BATTERIES, "allow_unfiltered": True}]).policy_for(USER)
    assert seen == [[]]


def test_permitted_without_filters_is_denied_unless_the_binding_says_it_means_all_rows(
    mock_mirage,
):
    """The mock's own case (Batteries: READ permitted, digitalFilters []). Unknown whether that means 'all rows'."""
    url, _ = mock_mirage
    assert provider(url, [BATTERIES]).policy_for(USER).tables == {}
    allowed = provider(url, [{**BATTERIES, "allow_unfiltered": True}]).policy_for(USER)
    assert allowed.tables == {TableName("memory", "default", "batteries"): TableRule()}


def test_not_permitted_is_denied_even_when_declared_unfiltered(mock_mirage):
    url, _ = mock_mirage
    policy = provider(url, [{**DAVID, "allow_unfiltered": True}]).policy_for(USER)
    assert policy.tables == {}


def test_a_user_the_mock_does_not_know_gets_no_policy(mock_mirage):
    url, _ = mock_mirage
    with pytest.raises(AuthorizationUnavailable):
        provider(url, [{**BATTERIES, "allow_unfiltered": True}]).policy_for(
            "someone@example.com"
        )


def test_a_request_the_mock_rejects_gets_no_policy(mock_mirage):
    url, seen = mock_mirage
    bad = MiragePolicyProvider(
        MirageSettings(base_url=url, api_key="not-a-uuid", cache_ttl_s=0),
        load_bindings([{**BATTERIES, "allow_unfiltered": True}]),
    )
    with pytest.raises(AuthorizationUnavailable):
        bad.policy_for(USER)
    assert seen == [["header X-Mirage-Key"]]
