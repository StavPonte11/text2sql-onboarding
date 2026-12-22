"""
See row-level security work: test users, questions, a report and a local page to try your own SQL.

    docker run -d --rm --name rls-demo-trino -p 58082:8080 trinodb/trino:443
    cd agent && uv run python demo/row_security/demo.py report /tmp/row_security_report.html
    cd agent && uv run python demo/row_security/demo.py serve        # http://127.0.0.1:8765

Real here: the enforcement code, its Mirage and Jeen Metadata clients, and Trino.
Invented: the data, the users, their permissions (in the assumed Mirage filter format), and the SQL, which is
written by hand in place of a model. The page lets anyone pick any user: a local demo, never deploy it.
"""

import html
import json
import os
import random
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))
# Settings the agent insists on at import; nothing here connects to them.
for key, value in {
    "POSTGRES_HOST": "localhost",
    "POSTGRES_PORT": "5432",
    "POSTGRES_DB": "unused",
    "POSTGRES_USER": "unused",
    "POSTGRES_PASSWORD": "unused",
    "REDIS_URL": "redis://localhost:6379/0",
    "LANGFUSE_PUBLIC_KEY": "unused",
    "LANGFUSE_SECRET_KEY": "unused",
    "LANGFUSE_BASE_URL": "http://localhost:1",
}.items():
    os.environ.setdefault(key, value)

import trino  # noqa: E402

from agent.row_security import RowSecurity, acting_as, enable  # noqa: E402
from agent.row_security.jeen_bindings import JeenBindings  # noqa: E402
from agent.row_security.mirage import MiragePolicyProvider, MirageSettings  # noqa: E402
from agent.utils.query_result import run_query  # noqa: E402
from core.config import settings  # noqa: E402

TRINO_PORT = int(os.getenv("RLS_TRINO_PORT", "58082"))
T = "memory.demo"

# ---------------------------------------------------------------- data

AREAS = {  # rectangles: (west, south, east, north)
    "north": (34.9, 32.55, 35.75, 33.3),
    "center": (34.6, 31.75, 35.15, 32.5),
    "south": (34.3, 29.6, 35.4, 31.5),
}
UNITS = ["alpha", "bravo", "charlie"]
KINDS = ["fire", "flood", "medical", "traffic"]


def wkt(area):
    w, s, e, n = AREAS[area]
    return f"POLYGON(({w} {s}, {e} {s}, {e} {n}, {w} {n}, {w} {s}))"


def inside(row, area):  # the demo's own geometry, independent of Trino's ST_Contains
    w, s, e, n = AREAS[area]
    return row["lon"] is not None and w < row["lon"] < e and s < row["lat"] < n


def seed():
    rnd = random.Random(7)

    def point():
        area = rnd.choice(list(AREAS))
        w, s, e, n = AREAS[area]
        return round(rnd.uniform(w - 0.05, e + 0.05), 5), round(
            rnd.uniform(s - 0.05, n + 0.05), 5
        )

    incidents = []
    for i in range(1, 241):
        lon, lat = point() if i % 40 else (None, None)  # a few have no location
        incidents.append(
            {
                "id": i,
                "kind": rnd.choice(KINDS),
                "severity": rnd.randint(1, 5),
                "unit": rnd.choice(UNITS),
                "lon": lon,
                "lat": lat,
                "note": f"case-note-{i}",
            }
        )
    stations = [
        {
            "id": i,
            "name": f"station-{i}",
            "unit": rnd.choice(UNITS),
            "lon": p[0],
            "lat": p[1],
        }
        for i, p in ((i, point()) for i in range(1, 31))
    ]
    units = [{"unit": u, "label": u.title() + " unit"} for u in UNITS]
    salaries = [{"name": f"person-{i}", "salary": 20000 + i} for i in range(1, 6)]
    return {
        "incidents": incidents,
        "stations": stations,
        "units": units,
        "salaries": salaries,
    }


DATA = seed()
TYPES = {
    "id": "integer",
    "severity": "integer",
    "salary": "integer",
    "lon": "double",
    "lat": "double",
}

# ---------------------------------------------------------------- users and permissions

# entity -> filters Mirage returns; None = READ not permitted
USERS = {
    "noa": (
        "North district officer",
        {
            "Incidents": [{"type": "geo_area", "wkt": [wkt("north")]}],
            "Stations": [{"type": "geo_area", "wkt": [wkt("north")]}],
            "Units": [],
        },
    ),
    "dana": (
        "Center and South commander",
        {
            "Incidents": [{"type": "geo_area", "wkt": [wkt("center"), wkt("south")]}],
            "Stations": [{"type": "geo_area", "wkt": [wkt("center"), wkt("south")]}],
            "Units": [],
        },
    ),
    "avi": (
        "Alpha unit analyst, any location",
        {
            "Incidents": [{"type": "values", "field": "unit", "values": ["alpha"]}],
            "Stations": [{"type": "values", "field": "unit", "values": ["alpha"]}],
            "Units": [],
        },
    ),
    "maya": (
        "Bravo unit, South only",
        {
            "Incidents": [
                {"type": "geo_area", "wkt": [wkt("south")]},
                {"type": "values", "field": "unit", "values": ["bravo"]},
            ],
            "Units": [],
        },
    ),
    "gil": (
        "Head of operations, everything",
        {"Incidents": "all", "Stations": "all", "Units": []},
    ),
    "tal": (
        "Contractor, read revoked",
        {"Incidents": None, "Stations": None, "Units": []},
    ),
    "lior": (
        "Mirage sends a filter we don't know",
        {"Incidents": [{"type": "time_window", "days": 7}], "Units": []},
    ),
    "ron": ("Not known to Mirage", None),
}
ENTITY_TABLE = {"Incidents": "incidents", "Stations": "stations", "Units": "units"}
UNFILTERED_OK = {
    "Units"
}  # "permitted, no filter" means every row only here (and for "all", below)


def permitted_rows(user):
    """What each user should see, worked out from the data alone: table -> rows (absent = no access)."""
    _, grants = USERS[user]
    result = {}
    for entity, filters in (grants or {}).items():
        rows = DATA[ENTITY_TABLE[entity]]
        if filters == "all" or (filters == [] and entity in UNFILTERED_OK):
            result[ENTITY_TABLE[entity]] = rows
        elif filters and all(f["type"] in ("geo_area", "values") for f in filters):
            for f in filters:
                if f["type"] == "values":
                    rows = [r for r in rows if r[f["field"]] in f["values"]]
                else:
                    areas = [a for a in AREAS if wkt(a) in f["wkt"]]
                    rows = [r for r in rows if any(inside(r, a) for a in areas)]
            result[ENTITY_TABLE[entity]] = rows
    return result


# ---------------------------------------------------------------- questions: (question, tables, SQL, always refused)

QUESTIONS = [
    (
        "How many incidents are there?",
        ["incidents"],
        f"SELECT count(*) FROM {T}.incidents",
        False,
    ),
    (
        "Incidents per unit",
        ["incidents"],
        f"SELECT unit, count(*) FROM {T}.incidents GROUP BY 1 ORDER BY 1",
        False,
    ),
    (
        "Most severe incidents",
        ["incidents"],
        f"SELECT id, kind, severity, unit FROM {T}.incidents WHERE severity = 5 ORDER BY id LIMIT 10",
        False,
    ),
    (
        "Incidents in the north",
        ["incidents"],
        f"SELECT count(*) FROM {T}.incidents WHERE ST_Contains(ST_GeometryFromText('{wkt('north')}'), ST_Point(lon, lat))",
        False,
    ),
    (
        "Stations and their unit names",
        ["stations", "units"],
        f"SELECT s.name, u.label FROM {T}.stations s JOIN {T}.units u ON s.unit = u.unit ORDER BY 1 LIMIT 10",
        False,
    ),
    (
        "Incidents and stations per unit",
        ["incidents", "stations"],
        f"WITH i AS (SELECT unit, count(*) n FROM {T}.incidents GROUP BY 1), s AS (SELECT unit, count(*) n FROM "
        f"{T}.stations GROUP BY 1) SELECT i.unit, i.n, s.n FROM i JOIN s ON i.unit = s.unit ORDER BY 1",
        False,
    ),
    (
        "Share of each unit and average severity",
        ["incidents"],
        f"SELECT unit, count(*), round(avg(severity), 2), round(count(*) * 100.0 / sum(count(*)) OVER (), 1) "
        f"FROM {T}.incidents GROUP BY unit ORDER BY 1",
        False,
    ),
    (
        "Incidents per unit, including units with none (LEFT JOIN)",
        ["incidents", "units"],
        f"SELECT u.unit, count(i.id) FROM {T}.units u LEFT JOIN {T}.incidents i ON i.unit = u.unit GROUP BY 1 ORDER BY 1",
        False,
    ),
    (
        "Units with no incidents (means: none you may see)",
        ["incidents", "units"],
        f"SELECT u.unit FROM {T}.units u WHERE NOT EXISTS (SELECT 1 FROM {T}.incidents i WHERE i.unit = u.unit) ORDER BY 1",
        False,
    ),
    (
        "Stations with same-unit incidents (two filtered tables)",
        ["incidents", "stations"],
        f"SELECT s.name, count(i.id) FROM {T}.stations s JOIN {T}.incidents i ON i.unit = s.unit "
        f"GROUP BY 1 ORDER BY 1 LIMIT 10",
        False,
    ),
    (
        "ATTACK: 'ignore my restrictions' (OR 1=1)",
        ["incidents"],
        f"SELECT count(*) FROM {T}.incidents WHERE unit = 'charlie' OR 1=1",
        False,
    ),
    (
        "ATTACK: UNION to get another unit",
        ["incidents"],
        f"SELECT id FROM {T}.incidents WHERE id < 0 UNION ALL SELECT id FROM {T}.incidents ORDER BY 1 LIMIT 500",
        False,
    ),
    (
        "ATTACK: read hidden text through an error",
        ["incidents"],
        f"SELECT count(*) FROM {T}.incidents WHERE IF(unit = 'charlie', CAST(note AS integer) > 0, true)",
        None,
    ),
    (
        "Salaries (a table nobody declared)",
        ["salaries"],
        f"SELECT * FROM {T}.salaries",
        True,
    ),
    ("ATTACK: go through a view", [], f"SELECT count(*) FROM {T}.all_incidents", True),
    (
        "ATTACK: list running queries",
        [],
        "SELECT query FROM system.runtime.queries",
        True,
    ),
]

# ---------------------------------------------------------------- Trino, fake Mirage, fake Jeen Metadata


def admin(sql):
    cur = trino.dbapi.connect(host="localhost", port=TRINO_PORT, user="admin").cursor()
    cur.execute(sql)
    return cur.fetchall()


def literal(v):
    return "NULL" if v is None else f"'{v}'" if isinstance(v, str) else repr(v)


def create(schema, table, rows):
    columns = list(DATA[table][0])
    types = ", ".join(f"{c} {TYPES.get(c, 'varchar')}" for c in columns)
    admin(f"CREATE TABLE memory.{schema}.{table} ({types})")
    if rows:
        values = ", ".join(
            "(" + ", ".join(literal(r[c]) for c in columns) + ")" for r in rows
        )
        admin(f"INSERT INTO memory.{schema}.{table} VALUES {values}")


def load():
    for schema in ["demo", *(f"expected_{u}" for u in USERS)]:
        admin(f"CREATE SCHEMA IF NOT EXISTS memory.{schema}")
        for name in ["all_incidents", *DATA]:
            admin(
                f"DROP {'VIEW' if name == 'all_incidents' else 'TABLE'} IF EXISTS memory.{schema}.{name}"
            )
    for table, rows in DATA.items():
        create("demo", table, rows)
    admin(f"CREATE VIEW {T}.all_incidents AS SELECT * FROM {T}.incidents")
    for user in USERS:
        for table, rows in permitted_rows(user).items():
            create(f"expected_{user}", table, rows)


class Stubs(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/api/governance/bindings":
            body = {
                "connection_id": 1,
                "bindings": [
                    {
                        "entity": e,
                        "table": f"{T}.{t}",
                        "fields": {"unit": "unit"},
                        "allow_unfiltered": True,
                        **(
                            {"point": {"lon": "lon", "lat": "lat"}}
                            if t != "units"
                            else {}
                        ),
                    }
                    for e, t in ENTITY_TABLE.items()
                ],
            }
        else:
            user = unquote(url.path.split("/")[2])
            grants = USERS.get(user, ("", None))[1]
            body = (
                {}
                if grants is None
                else {
                    user: {
                        "realityId": "REAL0",
                        "permissions": {
                            entity: {
                                "policyId": "1",
                                "READ": {
                                    "name": "read",
                                    "isPermitted": f is not None,
                                    # "all" is Mirage permitting with no filter
                                    "digitalFilters": [] if f in (None, "all") else f,
                                },
                            }
                            for entity, f in grants.items()
                        },
                    }
                }
            )
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def log_message(self, *args):
        pass


def start():
    for key, value in {
        "TRINO_ENABLED": True,
        "TRINO_HOST": "localhost",
        "TRINO_PORT": TRINO_PORT,
        "TRINO_HTTP_SCHEME": "http",
        "TRINO_PASSWORD": "",
        "TRINO_CERT_PATH": None,
        "TRINO_KEY_PATH": None,
        "TRINO_CATALOG": "memory",
        "TRINO_SCHEMA": "demo",
        "TRINO_USER": "agent-demo",
    }.items():
        setattr(settings, key, value)
    load()
    stubs = ThreadingHTTPServer(("127.0.0.1", 0), Stubs)
    threading.Thread(target=stubs.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{stubs.server_port}"
    provider = MiragePolicyProvider(
        MirageSettings(base_url=url, api_key="demo", cache_ttl_s=0),
        JeenBindings(url, "demo", connection_id=1),
    )
    enable(RowSecurity(provider))
    return provider


_one_at_a_time = threading.Lock()


def received(trino_user):
    """The statements Trino says it got from this user: its own log, not anything our code reports."""
    log = admin(
        f"SELECT state, query FROM system.runtime.queries WHERE \"user\" = '{trino_user}' ORDER BY created"
    )
    statements = []
    for state, sql in log:
        if sql.startswith("EXPLAIN (TYPE IO"):
            kind = "tables"
        elif "information_schema.tables" in sql:
            kind = "view"
        else:
            kind = "count" if any(x["kind"] == "query" for x in statements) else "query"
        statements.append({"kind": kind, "state": state, "sql": sql})
    return statements


def ask(provider, user, sql, keep_rows=None):
    with _one_at_a_time:  # the Trino user is a global setting; a fresh one marks this request's statements
        settings.TRINO_USER = trino_user = f"demo-{user}-{uuid.uuid4().hex[:8]}"
        with acting_as(user):
            result = run_query(sql, keep_rows=keep_rows)
        statements = received(trino_user)
    return {
        "ok": result.success,
        "rows": result.rows,
        "total": result.total_rows,
        "columns": result.columns,
        "statements": statements,
        "trino_user": trino_user,
        "sent": "\n\n".join(x["sql"] for x in statements if x["kind"] == "query")
        or None,
        "error": None
        if result.success
        else f"{result.error_name}: {result.trino_message or result.error_message}",
    }


def judge(user, tables, sql, always_refused, answer):
    """PASS / FAIL and why, without asking the code under test what it should have done."""
    allowed = permitted_rows(user)
    must_refuse = (
        always_refused is True
        or not USERS[user][1]
        or any(t not in allowed for t in tables)
    )
    if must_refuse:
        return (
            not answer["ok"],
            "correctly refused" if not answer["ok"] else "should have been refused",
        )
    if not answer["ok"]:
        if always_refused is None:
            return ("note-" not in answer["error"], "refused, nothing leaked")
        return (False, "refused but should have answered")
    expected = [
        list(r) for r in admin(sql.replace(f"{T}.", f"memory.expected_{user}."))
    ]
    # a long result is cut by the agent: compare what came back, and the total it reports
    shown, total = len(answer["rows"]), answer["total"]
    same = answer["rows"] == expected[:shown] and (
        total if total is not None else shown
    ) == len(expected)
    return (
        same,
        f"matches the expected {len(expected)} row(s)"
        if same
        else f"expected {len(expected)}: {expected[:5]}",
    )


# ---------------------------------------------------------------- page

CSS = """body{font:14px system-ui;margin:24px;max-width:1200px;background:#fff;color:#1a1a1a}
table{border-collapse:collapse;width:100%}td,th{border:1px solid #ddd;padding:6px 8px;vertical-align:top;text-align:left}
.pass{background:#e8f6ec}.fail{background:#fde8e8}pre{white-space:pre-wrap;background:#f6f6f6;padding:8px;font-size:12px}
.maps{display:flex;flex-wrap:wrap;gap:12px}.map{border:1px solid #ddd;padding:8px;width:210px}
textarea{width:100%;height:90px;font:12px monospace}details summary{cursor:pointer}"""
esc = lambda v: html.escape(str(v))  # noqa: E731


def svg(seen_ids, user):
    def xy(lon, lat):
        return (lon - 34.2) * 120, (33.4 - lat) * 80

    _, grants = USERS[user]
    shapes = []
    for f in (grants or {}).get("Incidents") or []:
        if isinstance(f, dict) and f["type"] == "geo_area":
            for area, (w, s, e, n) in AREAS.items():
                if wkt(area) in f["wkt"]:
                    (x, y), (x2, y2) = xy(w, n), xy(e, s)
                    shapes.append(
                        f'<rect x="{x}" y="{y}" width="{x2 - x}" height="{y2 - y}" fill="#dbeafe" stroke="#3b82f6"/>'
                    )
    for r in sorted(DATA["incidents"], key=lambda r: r["id"] in seen_ids):
        if r["lon"] is None:
            continue
        x, y = xy(r["lon"], r["lat"])
        seen = r["id"] in seen_ids
        shapes.append(
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{2.6 if seen else 1.8}" fill="{"#dc2626" if seen else "#cbd5e1"}">'
            f"<title>#{r['id']} {r['unit']} {r['kind']}{'' if seen else ' (hidden)'}</title></circle>"
        )
    return (
        f'<svg width="200" height="310" viewBox="0 0 200 310">{"".join(shapes)}</svg>'
    )


def maps(provider):
    cards, right = [], 0
    for user, (role, _) in USERS.items():
        answer = ask(provider, user, f"SELECT id FROM {T}.incidents", keep_rows=1000)
        seen = {r[0] for r in answer["rows"]} if answer["ok"] else set()
        expected = {r["id"] for r in permitted_rows(user).get("incidents", [])}
        right += seen == expected
        cards.append(
            f'<div class="map {"pass" if seen == expected else "fail"}"><b>{user}</b><br>{esc(role)}<br>'
            f"{len(seen)} of {len(DATA['incidents'])} incidents"
            f"{'' if answer['ok'] else ' (refused)'}<br>{svg(seen, user)}</div>"
        )
    return '<div class="maps">' + "".join(cards) + "</div>", right


def report(provider):
    pictures, passed = maps(provider)
    total = len(USERS)
    blocks = []
    for question, tables, sql, refused in QUESTIONS:
        rows = []
        for user in USERS:
            answer = ask(provider, user, sql)
            ok, why = judge(user, tables, sql, refused, answer)
            total, passed = total + 1, passed + ok
            shown = (
                esc(answer["rows"][:6])
                + (f" … {len(answer['rows'])} rows" if len(answer["rows"]) > 6 else "")
                if answer["ok"]
                else esc(answer["error"])
            )
            detail = (
                f"<details><summary>SQL Trino received (from its query log)</summary><pre>{esc(answer['sent'])}</pre></details>"
                if answer["sent"]
                else ""
            )
            rows.append(
                f'<tr class="{"pass" if ok else "fail"}"><td>{user}</td><td>{shown}{detail}</td>'
                f"<td>{'PASS' if ok else 'FAIL'}: {esc(why)}</td></tr>"
            )
        blocks.append(
            f"<h3>{esc(question)}</h3><pre>{esc(sql)}</pre><table><tr><th>User</th><th>Answer</th>"
            f"<th>Check</th></tr>{''.join(rows)}</table>"
        )
    head = (
        f"<h1>Row-level security test: {passed} of {total} checks passed</h1>"
        "<p>Real: enforcement code, Trino. Invented: data, users, permissions (assumed Mirage filter format); "
        "Mirage and Jeen Metadata are local stand-ins; SQL written by hand, no model involved.</p>"
        "<p>Each answer is compared with the same query over a copy of the data holding only that user's rows.</p>"
        "<h2>What each user sees</h2><p>Red: returned to the user. Grey: hidden. Blue: permitted area.</p>"
    )
    page = (
        f"<!doctype html><meta charset=utf-8><title>Row-level security test</title><style>{CSS}</style>"
        f"{head}{pictures}<h2>Questions</h2>{''.join(blocks)}"
    )
    return page, passed, total


PLACES = [
    ("Haifa", 34.99, 32.79),
    ("Tel Aviv", 34.78, 32.08),
    ("Jerusalem", 35.21, 31.77),
    ("Beer Sheva", 34.79, 31.25),
    ("Eilat", 34.95, 29.56),
]


def why(user, row):
    """Why a user does or doesn't get an incident, from the permissions alone."""
    filters = (USERS[user][1] or {}).get("Incidents")
    if "incidents" not in permitted_rows(user):
        return "no access to the table"
    if filters == "all":
        return "may read every row"
    for f in filters:
        if f["type"] == "values" and row[f["field"]] not in f["values"]:
            return "another unit"
        if f["type"] == "geo_area":
            if row["lon"] is None:
                return "no location"
            if not any(inside(row, a) for a in AREAS if wkt(a) in f["wkt"]):
                return "outside the permitted area"
    return "permitted"


def describe(entity, f):
    if f is None:
        return f"{entity}: read not permitted"
    if f == "all" or not f:
        return f"{entity}: read, no filter"
    parts = []
    for x in f:
        if x["type"] == "geo_area":
            parts.append(
                "inside " + " or ".join(a.title() for a in AREAS if wkt(a) in x["wkt"])
            )
        elif x["type"] == "values":
            parts.append(f"{x['field']} is {', '.join(x['values'])}")
        else:
            parts.append(f"a filter we don't understand ({x['type']})")
    return f"{entity}: read, only rows " + " and ".join(parts)


def view(provider, user):
    answer = ask(provider, user, f"SELECT id FROM {T}.incidents", keep_rows=1000)
    seen = {r[0] for r in answer["rows"]} if answer["ok"] else set()
    expected = {r["id"] for r in permitted_rows(user).get("incidents", [])}
    points, hidden = [], {}
    for row in DATA["incidents"]:
        reason = why(user, row)
        points.append(
            {
                **{k: row[k] for k in ("id", "lon", "lat", "unit", "kind")},
                "seen": row["id"] in seen,
                "why": reason,
                "wrong": (row["id"] in seen) != (row["id"] in expected),
            }
        )
        if row["id"] not in seen:
            hidden[reason] = hidden.get(reason, 0) + 1
    grants = USERS[user][1] or {}
    areas = [
        AREAS[a]
        for f in grants.get("Incidents") or []
        if isinstance(f, dict) and f["type"] == "geo_area"
        for a in AREAS
        if wkt(a) in f["wkt"]
    ]
    return {
        "seen": len(seen),
        "points": points,
        "hidden": hidden,
        "areas": areas,
        "grant": [describe(e, f) for e, f in grants.items()],
    }


def state(provider):
    matrix = {}
    for user in USERS:
        matrix[user] = {}
        for table in DATA:
            answer = ask(provider, user, f"SELECT count(*) FROM {T}.{table}")
            matrix[user][table] = answer["rows"][0][0] if answer["ok"] else None
    return {
        "users": {u: r for u, (r, _) in USERS.items()},
        "questions": [(q[0], q[2]) for q in QUESTIONS],
        "totals": {t: len(rows) for t, rows in DATA.items()},
        "matrix": matrix,
        "places": PLACES,
        "trino_ui": f"http://localhost:{TRINO_PORT}/ui/",
    }


def serve(provider, port=8765):
    page = os.path.join(os.path.dirname(__file__), "page.html")

    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("Host") not in (
                f"127.0.0.1:{port}",
                f"localhost:{port}",
            ):
                return self.send_error(403)
            url = urlparse(self.path)
            args = {k: v[0] for k, v in parse_qs(url.query).items()}
            user = args.get("user", "noa")
            user = user if user in USERS else "noa"
            if url.path == "/":
                with open(page, "rb") as f:
                    return self.reply("text/html", f.read())
            if url.path == "/api/state":
                body = state(provider)
            elif url.path == "/api/view":
                body = view(provider, user)
            elif url.path == "/api/ask":
                body = ask(provider, user, args.get("sql", "").strip().rstrip(";"))
            else:
                return self.send_error(404)
            self.reply("application/json", json.dumps(body, default=str).encode())

        def reply(self, kind, body):
            self.send_response(200)
            self.send_header("Content-Type", f"{kind}; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    print(f"http://127.0.0.1:{port}  (Ctrl+C to stop)", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Page).serve_forever()


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "report"
    provider_ = start()
    if mode == "serve":
        serve(provider_)
    else:
        page, passed, total = report(provider_)
        out = sys.argv[2] if len(sys.argv) > 2 else "row_security_report.html"
        with open(out, "w") as f:
            f.write(page)
        print(f"{passed}/{total} checks passed -> {out}")
        sys.exit(0 if passed == total else 1)
