"""
Build the big-answer question set (correct answers over --min-rows distinct rows) for the `bird` connection.

Sources:
  - benchmarks/big_answer_questions.json: questions written for this set at BIRD's difficulty (comparisons with an
    average, per-group conditions, year-over-year, previous-record, top-per-group, several tables). Each has a gold SQL
    and an independently written check SQL; both must return the same set of rows, or the question is dropped;
  - benchmarks/bird_data/bigset_cases.json (gitignored, optional): BIRD dev/train questions validated earlier against
    BIRD's SQLite databases and reviewed by hand; those over --min-rows distinct rows are reused.

Every gold SQL is run on the connection (count of all rows and of distinct rows); questions that fail or are at most
--min-rows distinct rows are dropped. Writes benchmarks/bird_data/big_answer_cases.json for run_eval.py and
big_answer_dropped.json (what was left out, and why).

Usage (from agent/, VPN up): .venv/bin/python benchmarks/big_answer_prepare.py [--min-rows 200]
"""

import argparse
import asyncio
import collections
import json
import pathlib

from agent.utils.jeen_metadata_client import get_jeen_metadata_client

HERE = pathlib.Path(__file__).parent
DATA = HERE / "bird_data"


async def sizes(jeen, cid: int, sql: str, sem: asyncio.Semaphore) -> tuple[int | None, int | None, str | None]:
    q = sql.strip().rstrip(";")
    async with sem:
        for attempt in range(4):  # the Jeen MCP server refuses sessions under load: retry those, not SQL errors
            try:
                res = await jeen.run_query(f"SELECT (SELECT count(*) FROM ({q}) AS a) AS n, "
                                           f"(SELECT count(*) FROM (SELECT DISTINCT * FROM ({q}) AS b) AS d) AS nd",
                                           max_rows=1, connection_id=cid)
                row = res["rows"][0]
                return int(row["n"]), int(row["nd"]), None
            except Exception as e:
                msg = str(e) or type(e).__name__
                if not ("MCP session" in msg or not str(e)) or attempt == 3:
                    return None, None, msg.split("failed: ", 1)[-1][:200]
                await asyncio.sleep(2 * (attempt + 1))


async def disagreement(jeen, cid: int, gold: str, check: str, sem: asyncio.Semaphore) -> str | None:
    """None when gold and check return the same set of rows, else what differs (or the error)."""
    g, c = gold.strip().rstrip(";"), check.strip().rstrip(";")
    q = (f"SELECT (SELECT count(*) FROM (SELECT * FROM ({g}) AS a EXCEPT SELECT * FROM ({c}) AS b) AS x) AS only_gold, "
         f"(SELECT count(*) FROM (SELECT * FROM ({c}) AS b EXCEPT SELECT * FROM ({g}) AS a) AS y) AS only_check")
    async with sem:
        for attempt in range(4):
            try:
                row = (await jeen.run_query(q, max_rows=1, connection_id=cid))["rows"][0]
                a, b = int(row["only_gold"]), int(row["only_check"])
                return None if a == b == 0 else f"gold and check disagree: {a} rows only in gold, {b} only in check"
            except Exception as e:
                msg = str(e) or type(e).__name__
                if not ("MCP session" in msg or not str(e)) or attempt == 3:
                    return "check failed: " + msg.split("failed: ", 1)[-1][:200]
                await asyncio.sleep(2 * (attempt + 1))


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--connection", type=int, default=1166)
    p.add_argument("--min-rows", type=int, default=200)
    p.add_argument("--concurrency", type=int, default=2)
    args = p.parse_args()

    new = json.loads((HERE / "big_answer_questions.json").read_text())
    for c in new:
        c.update(source="written", connection_id=args.connection)
    reused_file = DATA / "bigset_cases.json"
    reused = []
    if reused_file.exists():
        for c in json.loads(reused_file.read_text()):
            reused.append({k: c[k] for k in ("id", "db_id", "question", "evidence", "gold_sql")}
                          | {"source": f"bird {c['source']}", "connection_id": args.connection})

    jeen, sem = get_jeen_metadata_client(), asyncio.Semaphore(args.concurrency)
    cases = new + reused
    got = await asyncio.gather(*(sizes(jeen, args.connection, c["gold_sql"], sem) for c in cases))
    for c, (n, nd, err) in zip(cases, got):
        c.update(gold_rows=n, gold_distinct_rows=nd, gold_error=err)
    checked = [c for c in cases if c.get("check_sql") and not c["gold_error"]]
    diffs = await asyncio.gather(*(disagreement(jeen, args.connection, c["gold_sql"], c["check_sql"], sem) for c in checked))
    for c, d in zip(checked, diffs):
        if d:
            c.update(gold_error=d, gold_distinct_rows=None)
    keep = [c for c in cases if c["gold_distinct_rows"] is not None and c["gold_distinct_rows"] > args.min_rows]
    (DATA / "big_answer_cases.json").write_text(json.dumps(keep, indent=1))
    dropped = [{"id": c["id"], "db_id": c["db_id"], "source": c["source"], "question": c["question"],
                "reason": c["gold_error"] or f"only {c['gold_distinct_rows']} distinct rows"} for c in cases if c not in keep]
    (DATA / "big_answer_dropped.json").write_text(json.dumps(dropped, indent=1))

    print(f"written: {len(new)} | reused: {len(reused)} | kept (over {args.min_rows} distinct rows): {len(keep)}")
    for c in cases:
        if c not in keep:
            why = c["gold_error"] or f"only {c['gold_distinct_rows']} distinct rows"
            print(f"  dropped {c['id']} ({c['db_id']}): {why}")
    print("by source:", dict(collections.Counter(c["source"] for c in keep)))
    print("by database:", dict(collections.Counter(c["db_id"] for c in keep).most_common()))
    d = [c["gold_distinct_rows"] for c in keep]
    print(f"distinct rows: 201-500 {sum(x <= 500 for x in d)} | 501-1000 {sum(500 < x <= 1000 for x in d)} "
          f"| over 1000 {sum(x > 1000 for x in d)} | largest {max(d, default=0)}")


if __name__ == "__main__":
    asyncio.run(main())
