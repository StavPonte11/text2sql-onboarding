"""The Mirage adapter over real HTTP. The digitalFilters format is our PROPOSAL (Mirage's isn't known yet)."""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import pytest

from agent.row_security.jeen_bindings import JeenBindings
from agent.row_security.mirage import (
    MiragePolicyProvider,
    MirageSettings,
    load_bindings,
)
from agent.row_security.policy import (
    AreaFilter,
    AuthorizationUnavailable,
    TableName,
    TableRule,
    ValuesFilter,
)

from .conftest import NORTH, name

KEY = "00000000-0000-0000-0000-000000000000"
BINDINGS = load_bindings(
    [
        {
            "entity": "Events",
            "table": "memory.default.events",
            "point": {"lon": "lon", "lat": "lat"},
            "fields": {"region": "region"},
        },
        {"entity": "Units", "table": "memory.default.units", "allow_unfiltered": True},
        {"entity": "Sites", "table": "memory.default.sites", "wkt_column": "shape"},
    ]
)


def permission(permitted=True, filters=()):
    return {
        "policyId": "1",
        "READ": {
            "name": "read",
            "isPermitted": permitted,
            "digitalFilters": list(filters),
        },
    }


class Mirage:
    """A server speaking the mock's contract (python-core-utils wiremock/mappings/mirage-permissions.json)."""

    def __init__(self):
        self.users, self.status, self.requests, self.reality = {}, 200, [], "REAL0"
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                url = urlparse(self.path)
                outer.requests.append(
                    (url.path, parse_qs(url.query), dict(self.headers))
                )
                user = unquote(url.path.split("/")[2])
                body = (
                    {
                        user: {
                            "realityId": outer.reality,
                            "permissions": outer.users[user],
                        }
                    }
                    if user in outer.users
                    else {}
                )
                self.send_response(outer.status)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"


@pytest.fixture
def mirage():
    server = Mirage()
    yield server
    server.server.shutdown()


def provider(url, **overrides):
    return MiragePolicyProvider(
        MirageSettings(base_url=url, api_key=KEY, **overrides), BINDINGS
    )


def test_the_request_follows_the_mock_contract(mirage):
    mirage.users["a@x.com"] = {}
    provider(mirage.url).policy_for("a@x.com")
    path, query, headers = mirage.requests[0]
    assert path == "/users/a@x.com/permissions"
    assert query["entityIds"] == ["Events,Units,Sites"] and query["policyId"] == ["1"]
    lower = {k.lower(): v for k, v in headers.items()}
    assert (
        lower["x-mirage-key"] == KEY
        and lower["x-reality-id"] == "REAL0"
        and lower["x-mirage-version"] == "7"
    )


def test_filters_become_table_rules(mirage):
    mirage.users["a"] = {
        "Events": permission(
            filters=[
                {"type": "geo_area", "wkt": [NORTH]},
                {"type": "values", "field": "region", "values": ["north"]},
            ]
        ),
        "Units": permission(),
        "Sites": permission(filters=[{"type": "geo_area", "wkt": [NORTH]}]),
    }
    policy = provider(mirage.url).policy_for("a")
    assert policy.tables[name("events")] == TableRule(
        (
            AreaFilter(areas=(NORTH,), lon_column="lon", lat_column="lat"),
            ValuesFilter("region", ("north",)),
        )
    )
    assert policy.tables[name("units")] == TableRule()
    assert policy.tables[name("sites")] == TableRule(
        (AreaFilter(areas=(NORTH,), wkt_column="shape"),)
    )


@pytest.mark.parametrize(
    "entry",
    [
        permission(permitted=False),
        permission(permitted="true"),
        {"policyId": "1"},
        permission(),  # no filters on a table that isn't declared readable without any
        permission(filters=[{"type": "something_new"}]),
        permission(filters=[{"type": "geo_area", "wkt": []}]),
        permission(filters=[{"type": "geo_area", "wkt": ["CIRCLE(1 1, 5)"]}]),
        permission(filters=[{"type": "values", "field": "unmapped", "values": [1]}]),
        permission(
            filters=[{"type": "values", "field": "region", "values": [{"x": 1}]}]
        ),
        permission(filters=[{"type": "geo_area", "wkt": [NORTH], "negate": True}]),
    ],
)
def test_anything_not_fully_understood_denies_the_table(mirage, entry):
    mirage.users["a"] = {"Events": entry}
    assert name("events") not in provider(mirage.url).policy_for("a").tables


def test_entities_without_a_binding_give_nothing(mirage):
    mirage.users["a"] = {"Batteries": permission()}
    assert provider(mirage.url).policy_for("a").tables == {}


@pytest.mark.parametrize(
    "break_it",
    [
        lambda m: setattr(m, "status", 500),
        lambda m: setattr(m, "status", 404),
        lambda m: setattr(m, "reality", "REAL1"),
        lambda m: m.users.clear(),  # the answer doesn't name the user
    ],
)
def test_no_usable_answer_is_an_error_not_a_policy(mirage, break_it):
    mirage.users["a"] = {"Units": permission()}
    break_it(mirage)
    with pytest.raises(AuthorizationUnavailable):
        provider(mirage.url).policy_for("a")


def test_an_unreachable_mirage_is_an_error():
    with pytest.raises(AuthorizationUnavailable):
        provider("http://127.0.0.1:1", timeout_s=0.5).policy_for("a")


def test_revocation_applies_when_the_cache_expires(mirage):
    mirage.users["a"] = {"Units": permission()}
    now = [0.0]
    cached = MiragePolicyProvider(
        MirageSettings(base_url=mirage.url, api_key=KEY, cache_ttl_s=30),
        BINDINGS,
        clock=lambda: now[0],
    )
    assert name("units") in cached.policy_for("a").tables
    mirage.users["a"] = {"Units": permission(permitted=False)}
    now[0] = 29
    assert name("units") in cached.policy_for("a").tables
    now[0] = 31
    assert cached.policy_for("a").tables == {}


def test_an_expired_entry_is_not_reused_when_mirage_fails(mirage):
    mirage.users["a"] = {"Units": permission()}
    now = [0.0]
    cached = MiragePolicyProvider(
        MirageSettings(base_url=mirage.url, api_key=KEY, cache_ttl_s=30),
        BINDINGS,
        clock=lambda: now[0],
    )
    cached.policy_for("a")
    mirage.status, now[0] = 500, 31
    with pytest.raises(AuthorizationUnavailable):
        cached.policy_for("a")


@pytest.mark.parametrize(
    "binding",
    [
        {"entity": "E", "table": "events"},
        {"entity": "E", "table": "a.b.c", "allow_unfilterd": True},
        {"entity": "E", "table": "a.b.c", "point": {"lon": "x"}},
    ],
)
def test_a_wrong_binding_is_rejected_at_load(binding):
    with pytest.raises((ValueError, KeyError)):
        load_bindings([binding])


@pytest.mark.skipif(
    not os.getenv("MIRAGE_MOCK_URL"),
    reason="set MIRAGE_MOCK_URL to the python-core-utils WireMock",
)
def test_against_the_team_mock():
    bindings = load_bindings(
        [
            {
                "entity": "Batteries",
                "table": "memory.default.batteries",
                "allow_unfiltered": True,
            },
            {
                "entity": "DavidBatteries",
                "table": "memory.default.david",
                "allow_unfiltered": True,
            },
        ]
    )
    policy = MiragePolicyProvider(
        MirageSettings(base_url=os.environ["MIRAGE_MOCK_URL"], api_key=KEY), bindings
    ).policy_for("test@example.com")
    assert policy.tables == {TableName("memory", "default", "batteries"): TableRule()}


class Jeen:
    """GET /api/governance/bindings as jeen-metadata serves it (lib/security/data-bindings-api.ts)."""

    def __init__(self):
        self.status, self.requests = 200, []
        self.body = {
            "connection_id": 7,
            "bindings": [
                {
                    "entity": "Events",
                    "table": "memory.default.events",
                    "point": {"lon": "lon", "lat": "lat"},
                    "fields": {"region": "region"},
                    "allow_unfiltered": False,
                },
                {
                    "entity": "Units",
                    "table": "memory.default.units",
                    "fields": {},
                    "allow_unfiltered": True,
                },
            ],
        }
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.requests.append((self.path, self.headers.get("Authorization")))
                self.send_response(outer.status)
                self.end_headers()
                self.wfile.write(
                    outer.body
                    if isinstance(outer.body, bytes)
                    else json.dumps(outer.body).encode()
                )

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"


@pytest.fixture
def jeen():
    server = Jeen()
    yield server
    server.server.shutdown()


def test_bindings_come_from_jeen_metadata(jeen, mirage):
    mirage.users["a"] = {
        "Units": permission(),
        "Events": permission(filters=[{"type": "geo_area", "wkt": [NORTH]}]),
    }
    source = JeenBindings(jeen.url, "mcp_k", connection_id=7)
    policy = MiragePolicyProvider(
        MirageSettings(base_url=mirage.url, api_key=KEY), source
    ).policy_for("a")
    assert set(policy.tables) == {name("events"), name("units")}
    assert jeen.requests == [
        ("/api/governance/bindings?connection_id=7", "Bearer mcp_k")
    ]


def test_a_removed_binding_takes_effect_when_the_cache_expires(jeen, mirage):
    mirage.users["a"] = {"Units": permission()}
    now = [0.0]
    cached = MiragePolicyProvider(
        MirageSettings(base_url=mirage.url, api_key=KEY, cache_ttl_s=30),
        JeenBindings(jeen.url, "k", connection_id=7),
        clock=lambda: now[0],
    )
    assert name("units") in cached.policy_for("a").tables
    jeen.body, now[0] = {"connection_id": 7, "bindings": []}, 31
    assert cached.policy_for("a").tables == {}


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (503, {"error": "bindings_unavailable"}),
        (401, {"error": "Invalid API key"}),
        (200, b"<html>"),
        (200, {"connection_id": 8, "bindings": []}),
        (200, {"connection_id": 7}),
        (200, {"connection_id": 7, "bindings": [{"entity": "E", "table": "events"}]}),
        (
            200,
            {
                "connection_id": 7,
                "bindings": [{"entity": "E", "table": "a.b.c", "new_rule": 1}],
            },
        ),
    ],
)
def test_without_usable_bindings_there_is_no_policy(jeen, mirage, status, body):
    mirage.users["a"] = {"Units": permission()}
    jeen.status, jeen.body = status, body
    provider_ = MiragePolicyProvider(
        MirageSettings(base_url=mirage.url, api_key=KEY),
        JeenBindings(jeen.url, "k", connection_id=7),
    )
    with pytest.raises(AuthorizationUnavailable):
        provider_.policy_for("a")
