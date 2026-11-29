"""
Prepare BIRD mini-dev (PostgreSQL, 2026 revision, 500 questions) for the `bird` Jeen connection.

1. Download data/mini_dev_postgresql.jsonl from huggingface.co/datasets/birdsql/bird_mini_dev (CC-BY-SA-4.0) into
   benchmarks/bird_data/ (gitignored) unless it is already there.
2. Convert each gold SQL to the connection's naming: every BIRD database is a schema `bird_<db_id>`, and column
   names are snake_case (lowercase, non-alphanumerics -> "_", leading digit -> "_" prefix), e.g.
   "Free Meal Count (Ages 5-17)" -> free_meal_count_ages_5_17.
3. Run `SELECT count(*) FROM (<gold>)` once per question through Jeen run_query (read-only, no LLM) to get the size
   of the correct answer and to drop gold queries that fail on this copy.
4. Split the working questions into `compare` and `heldout`, stratified by database x answer shape x answer size,
   with a fixed seed, and write benchmarks/bird_data/cases.json.

Usage (from agent/, VPN up): .venv/bin/python benchmarks/bird_prepare.py [--connection 1166] [--heldout 0.6]
"""

import argparse
import asyncio
import collections
import json
import pathlib
import random
import re
import urllib.request

import sqlglot
from sqlglot import exp

from agent.utils.jeen_metadata_client import get_jeen_metadata_client

HERE = pathlib.Path(__file__).parent
DATA = HERE / "bird_data"
SOURCE_URL = "https://huggingface.co/datasets/birdsql/bird_mini_dev/resolve/main/data/mini_dev_postgresql.jsonl"
SEED = 20261126


def snake(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return f"_{s}" if s[:1].isdigit() else s


def convert(sql: str, db_id: str, columns: dict[str, set[str]]) -> str:
    """Qualify tables with bird_<db_id> and rename columns to the connection's snake_case names."""
    schema = f"bird_{db_id}"
    known = set().union(*columns.values()) if columns else set()
    tree = sqlglot.parse_one(sql, read="postgres")
    ctes = {c.alias_or_name for c in tree.find_all(exp.CTE)}
    for t in tree.find_all(exp.Table):
        if t.name in ctes or t.args.get("db"):
            continue
        t.set("this", exp.to_identifier(snake(t.name)))
        t.set("db", exp.to_identifier(schema))
    for col in tree.find_all(exp.Column):
        ident = col.this
        if isinstance(ident, exp.Identifier):
            new = snake(ident.name)
            if new != ident.name and new in known:
                col.set("this", exp.to_identifier(new))
    return tree.sql(dialect="postgres")


def shape(sql: str) -> str:
    tree = sqlglot.parse_one(sql, read="postgres")
    top = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    if top is not None and top.args.get("group"):
        return "grouped"
    if top is not None and any(top.find_all(exp.AggFunc)):
        return "aggregate"
    return "listing"


def size_bucket(n: int) -> str:
    return "0" if n == 0 else "1" if n == 1 else "2-50" if n <= 50 else "51-100" if n <= 100 else "101-999" if n < 1000 else "1000+"


async def load_columns(jeen, cid: int) -> dict[str, dict[str, set[str]]]:
    res = await jeen.run_query("SELECT table_schema, table_name, column_name FROM information_schema.columns "
                               "WHERE table_schema LIKE 'bird_%'", max_rows=1000, connection_id=cid)
    assert not res.get("truncated"), "more than 1000 columns: page the information_schema query"
    out: dict[str, dict[str, set[str]]] = collections.defaultdict(lambda: collections.defaultdict(set))
    for r in res["rows"]:
        out[r["table_schema"].removeprefix("bird_")][r["table_name"]].add(r["column_name"])
    return out


async def count_rows(jeen, cid: int, sql: str, sem: asyncio.Semaphore) -> tuple[int | None, str | None]:
    async with sem:
        for attempt in range(4):  # the Jeen MCP server refuses sessions under load: retry those, not SQL errors
            try:
                res = await jeen.run_query(f"SELECT count(*) AS n FROM ({sql}) AS _q", max_rows=1, connection_id=cid)
                return int(res["rows"][0]["n"]), None
            except Exception as e:
                msg = str(e)
                if "MCP session" not in msg or attempt == 3:
                    return None, msg.split("failed: ", 1)[-1][:300]
                await asyncio.sleep(2 * (attempt + 1))


def split(cases: list[dict], heldout: float) -> None:
    strata = collections.defaultdict(list)
    for c in cases:
        strata[(c["db_id"], c["shape"], c["size_bucket"])].append(c)
    rng = random.Random(SEED)
    carry = 0.0  # spreads rounding across strata so the overall ratio stays on target
    for key in sorted(strata):
        group = strata[key]
        rng.shuffle(group)
        exact = len(group) * heldout + carry
        k = int(round(exact))
        carry = exact - k
        for i, c in enumerate(group):
            c["split"] = "heldout" if i < k else "compare"


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--connection", type=int, default=1166)
    p.add_argument("--heldout", type=float, default=0.6, help="share of questions held out (default 0.6 = 300 of 500)")
    p.add_argument("--concurrency", type=int, default=3)
    args = p.parse_args()

    DATA.mkdir(exist_ok=True)
    src = DATA / "mini_dev_postgresql.jsonl"
    if not src.exists():
        urllib.request.urlretrieve(SOURCE_URL, src)
    rows = [json.loads(line) for line in src.read_text().splitlines() if line.strip()]

    jeen = get_jeen_metadata_client()
    columns = await load_columns(jeen, args.connection)
    cases = []
    for r in rows:
        case = {"id": r["question_id"], "connection_id": args.connection, "db_id": r["db_id"], "difficulty": r["difficulty"], "question": r["question"],
                "evidence": r.get("evidence") or "", "gold_sql_original": r["SQL"]}
        try:
            case["gold_sql"] = convert(r["SQL"], r["db_id"], columns.get(r["db_id"], {}))
            case["shape"] = shape(case["gold_sql"])
        except Exception as e:
            case.update(gold_sql=None, shape=None, gold_error=f"convert: {e}"[:300])
        cases.append(case)

    sem = asyncio.Semaphore(args.concurrency)
    todo = [c for c in cases if c["gold_sql"]]
    counts = await asyncio.gather(*(count_rows(jeen, args.connection, c["gold_sql"], sem) for c in todo))
    for c, (n, err) in zip(todo, counts):
        c["gold_rows"], c["gold_error"] = n, err
    ok = [c for c in cases if c.get("gold_rows") is not None]
    for c in ok:
        c["size_bucket"] = size_bucket(c["gold_rows"])
    split(ok, args.heldout)
    (DATA / "cases.json").write_text(json.dumps(cases, indent=1))

    bad = [c for c in cases if c.get("gold_rows") is None]
    print(f"{len(rows)} questions | gold runs on this copy: {len(ok)} | dropped: {len(bad)}")
    for c in bad[:15]:
        print(f"  #{c['id']} {c['db_id']}: {c['gold_error'][:150]}")
    print("\nanswer size     total  compare  heldout")
    order = ["0", "1", "2-50", "51-100", "101-999", "1000+"]
    for b in order:
        bs = [c for c in ok if c["size_bucket"] == b]
        print(f"  {b:12}{len(bs):>8}{sum(c['split'] == 'compare' for c in bs):>9}{sum(c['split'] == 'heldout' for c in bs):>9}")
    print("\nshape           total  compare  heldout")
    for s in ("aggregate", "grouped", "listing"):
        ss = [c for c in ok if c["shape"] == s]
        print(f"  {s:12}{len(ss):>8}{sum(c['split'] == 'compare' for c in ss):>9}{sum(c['split'] == 'heldout' for c in ss):>9}")
    big = sorted((c["gold_rows"] for c in ok), reverse=True)[:10]
    print(f"\nlargest answers (rows): {big}")


if __name__ == "__main__":
    asyncio.run(main())
