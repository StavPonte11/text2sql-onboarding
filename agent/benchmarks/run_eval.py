"""
Evaluate the structured agent's refiner with and without a row limit, from the same first SQL.

The limit is refiner.REFINER_PREVIEW_ROWS (rows of each query result shown to the refiner LLM). Each --setting sets
it for one pass over all questions, e.g. --setting unlimited=all --setting limit50=50.

Per question:
  1. draft — the agent's real first steps run once: init_flags -> init_skills -> extractor -> schema_explorer
     (the connection's catalog from Jeen) -> query_builder. The draft SQL is cached in the output folder, so every
     setting (and a re-run) starts from the same SQL; the draft is scored too ("no refiner").
  2. refine — the refiner subgraph from that draft, once per --setting, SQL executed through Jeen on the question's
     connection (SQL_EXECUTION_BACKEND=jeen).
  3. score — BIRD-style execution match: the final SQL's rows equal the gold rows as sets (column order matters,
     duplicates and row order don't), computed inside the database with EXCEPT both ways, so Jeen's 1000-row
     cap does not limit scoring.

Measured per refiner round: total result rows, rows the refiner LLM was actually shown (parsed back from the
`Data Sample` text it received), prompt characters, and per LLM call the prompt/output tokens and node name.
Sanity checks compare settings on the same question and print every violation:
  - a round whose result has more rows than a setting's preview limit must show exactly `limit` rows;
  - an unlimited setting must show min(total, 1000) rows;
  - on the same draft, a round over the limit must cost the limited setting fewer prompt tokens.

Usage (from agent/, VPN up):
  .venv/bin/python benchmarks/run_eval.py --cases benchmarks/bird_data/aw_cases.json --name aw \
      --setting unlimited=all --setting limit50=50 [--tokens-per-minute 150000] [--mode fast --concurrency 3]
Cases file: JSON list of {id, question, gold_sql, connection_id, [evidence], [split], [tags...]}.
"""

import argparse
import ast
import asyncio
import collections
import contextvars
import datetime
import json
import logging
import pathlib
import re
import statistics
import time
import uuid
import warnings
from typing import Any

import sqlglot
import tiktoken

warnings.filterwarnings("ignore")
logging.disable(logging.WARNING)

from langchain_core.callbacks import AsyncCallbackHandler  # noqa: E402
from langchain_core.runnables import RunnableLambda  # noqa: E402

import agent.nodes.refiner as refiner  # noqa: E402
from agent.utils import sql_executor  # noqa: E402

HERE = pathlib.Path(__file__).parent
JEEN_CAP = sql_executor.JEEN_MAX_ROWS

# --strip-agent-limit: the query builder tends to end every query with LIMIT 100, which cuts any answer over 100 rows.
# With the flag, the outermost LIMIT of 100 or more (that default cap, not a "top 5") is removed from the SQL the
# refiner runs and from the SQL that is scored, so only REFINER_PREVIEW_ROWS limits what the refiner sees.
STRIP_FROM = 100
_strip_agent_limit = False


def drop_agent_limit(sql: str) -> str:
    if not _strip_agent_limit or not sql:
        return sql
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
        limit = tree.args.get("limit")
        if limit is None or int(limit.expression.this) < STRIP_FROM:
            return sql
        tree.set("limit", None)
        return tree.sql(dialect="postgres")
    except Exception:
        return sql


_original_execute = sql_executor.execute


async def _execute_without_agent_limit(sql, runtime_flags, connection_id, trino=None, **kw):
    if trino is not None:
        kw["trino"] = trino
    return await _original_execute(drop_agent_limit(sql), runtime_flags, connection_id, **kw)


sql_executor.execute = _execute_without_agent_limit

# ── measurement ───────────────────────────────────────────────────────────────

_rounds: contextvars.ContextVar[list | None] = contextvars.ContextVar("rounds", default=None)
_original_agent_node = refiner.agent_node


def _rows_shown(data: str | None) -> int:
    """Rows in the Data Sample text the refiner received: str([columns] + rows)."""
    if not data or data == "[]":
        return 0
    try:
        return max(len(ast.literal_eval(data)) - 1, 0)
    except Exception:
        return -1  # not a plain list: unknown


async def _measured_agent_node(state, config=None):
    rounds = _rounds.get()
    if rounds is not None:
        data = state.get("current_result_data")
        rounds.append({"total_rows": state.get("current_result_row_count"), "rows_shown": _rows_shown(data),
                       "data_chars": len(data or ""), "error": bool(state.get("trino_error")),
                       "error_text": (state.get("trino_error") or "")[:300],
                       "sql": state.get("sql_query") or ""})
    return await _original_agent_node(state, config)


refiner.agent_node = _measured_agent_node
from agent.nodes import refiner_graph  # noqa: E402  (built after the patch, so it uses the measured node)
from agent.nodes.extractor import extractor_node  # noqa: E402
from agent.nodes.init_flags import init_flags_node  # noqa: E402
from agent.nodes.init_skills import init_skills_node  # noqa: E402
from agent.nodes.query_builder import query_builder_node  # noqa: E402
from agent.nodes.schema_explorer import schema_explorer_node  # noqa: E402
from agent.utils.jeen_metadata_client import get_jeen_metadata_client  # noqa: E402


# --tokens-per-minute: a question's LLM calls (first SQL + refiner) may use at most this many input + output tokens in
# any 60 seconds, like the provider of the environment being simulated. A call that would go over is rejected before
# it is sent, as a provider's rate limit would; the question then counts as failed ("rate limit").
_tpm_limit: int | None = None
_encoding = tiktoken.get_encoding("o200k_base")  # gpt-oss's tokenizer family; estimates a prompt before it is sent


CHAT_FORMAT_TOKENS = 74  # the model reports exactly this many more prompt tokens than the messages' text (measured)


def estimate_tokens(messages) -> int:
    text = sum(len(_encoding.encode(str(m.content), disallowed_special=())) for batch in messages for m in batch)
    return text + CHAT_FORMAT_TOKENS


class RateLimited(Exception):
    pass


def window_tokens(events: list[tuple[float, int]], now: float) -> int:
    return sum(n for t, n in events if now - 60 < t <= now)


def peak_per_minute(events: list[tuple[float, int]]) -> int:
    """The most tokens inside any 60-second window (windows ending at each call)."""
    return max((window_tokens(events, t) for t, _ in events), default=0)


class TokenCounter(AsyncCallbackHandler):
    """Per LLM call: graph node, prompt and output tokens (from the provider's usage report), start and end time.

    `history` is the question's earlier calls as (end time, tokens), so the per-minute limit covers the whole question.
    """

    raise_error = True  # so a RateLimited raised here aborts the LLM call

    def __init__(self, history: list[tuple[float, int]] | None = None):
        self.calls: list[dict] = []
        self.history = history if history is not None else []
        self.limited = False
        self._node: dict[Any, str] = {}
        self._start: dict[Any, float] = {}
        self._est: dict[Any, int] = {}

    async def on_chat_model_start(self, serialized, messages, *, run_id, metadata=None, **kw):
        node = (metadata or {}).get("langgraph_node") or (kw.get("name")) or "?"
        now = time.time()
        est = estimate_tokens(messages)
        if _tpm_limit:
            used = window_tokens(self.history, now)
            if used + est > _tpm_limit:
                self.limited = True
                self.calls.append({"node": node, "in": 0, "out": 0, "start": now, "end": now, "rejected": True,
                                   "estimated_in": est, "used_last_minute": used})
                raise RateLimited(f"rate limit: {used} tokens in the last minute + ~{est} for this call > {_tpm_limit}")
        self._node[run_id], self._start[run_id], self._est[run_id] = node, now, est

    async def on_llm_end(self, response, *, run_id, **kw):
        usage = {}
        for gens in response.generations or []:
            for g in gens:
                um = getattr(getattr(g, "message", None), "usage_metadata", None)
                if um:
                    usage = um
        if not usage and response.llm_output:
            tu = response.llm_output.get("token_usage") or {}
            usage = {"input_tokens": tu.get("prompt_tokens"), "output_tokens": tu.get("completion_tokens")}
        end = time.time()
        call = {"node": self._node.pop(run_id, "?"), "in": usage.get("input_tokens") or 0,
                "out": usage.get("output_tokens") or 0, "start": self._start.pop(run_id, end), "end": end,
                "estimated_in": self._est.pop(run_id, 0)}
        self.calls.append(call)
        self.history.append((end, call["in"] + call["out"]))


# ── database helpers (through Jeen, with retries for session errors) ─────────

async def _jeen(sql: str, cid: int, max_rows: int) -> dict:
    jeen = get_jeen_metadata_client()
    for attempt in range(4):
        try:
            return await jeen.run_query(sql, max_rows=max_rows, connection_id=cid)
        except Exception as e:
            if "MCP session" not in str(e) or attempt == 3:
                raise
            await asyncio.sleep(2 * (attempt + 1))


def _strip(sql: str) -> str:
    return sql.strip().rstrip(";").strip()


async def strict_match(pred: str, gold: str, cid: int) -> tuple[bool, str | None]:
    """BIRD's official rule: the same set of rows, values compared exactly. Computed in the database (EXCEPT both
    ways), so it also works for results larger than Jeen's 1000-row cap."""
    p, g = _strip(pred), _strip(gold)
    q = (f"SELECT count(*) AS n FROM ((SELECT * FROM ({p}) AS p EXCEPT SELECT * FROM ({g}) AS g) "
         f"UNION ALL (SELECT * FROM ({g}) AS g EXCEPT SELECT * FROM ({p}) AS p)) AS d")
    try:
        res = await _jeen(q, cid, 1)
        return int(res["rows"][0]["n"]) == 0, None
    except Exception as e:
        return False, str(e).split("failed: ", 1)[-1][:200]


FLOAT_DECIMALS = 6


def _norm(v):
    """Numbers (Jeen returns them as text) rounded to FLOAT_DECIMALS places; everything else as is."""
    if v is None:
        return None
    try:
        return round(float(v), FLOAT_DECIMALS) + 0.0
    except (TypeError, ValueError):
        return str(v)


async def score(pred: str, gold: str, cid: int) -> dict:
    """correct: same set of rows with numbers rounded to 6 decimals (so 0.9049079754601227 == 0.904907975460123);
    correct_strict: BIRD's exact rule. When either result exceeds Jeen's 1000-row cap, the tolerant check falls back
    to the strict one."""
    strict, err = await strict_match(pred, gold, cid)
    out = {"correct_strict": strict, "score_error": err}
    if strict or (err and "same number of columns" in err):
        return {**out, "correct": strict}
    try:
        a, b = await _jeen(_strip(pred), cid, JEEN_CAP), await _jeen(_strip(gold), cid, JEEN_CAP)
    except Exception as e:
        return {**out, "correct": False, "score_error": err or str(e).split("failed: ", 1)[-1][:200]}
    if a.get("truncated") or b.get("truncated"):
        return {**out, "correct": strict}
    rows = lambda res: {tuple(_norm(r.get(c)) for c in res["columns"]) for r in res["rows"]}
    same = len(a["columns"]) == len(b["columns"]) and rows(a) == rows(b)
    return {**out, "correct": same, "score_error": None if same else err}


# ── infrastructure errors ─────────────────────────────────────────────────────
# A database, Jeen or LLM-endpoint failure is not the model's mistake: such questions are marked infra_error, left out
# of the accuracy, and retried by the next run of the same command. SQL errors (wrong column, syntax) still count.
INFRA_PATTERNS = ("remaining connection slots", "too many connections", "mcp session", "could not open",
                  "connection refused", "connection reset", "server closed the connection", "timed out", "timeout",
                  "apiconnectionerror", "apitimeouterror", "connection error", "service unavailable", "bad gateway")
HTTP_GATEWAY = re.compile(r"\b50[234]\b")
MODEL_FAULTS = ("statement timeout",)  # Postgres cancelled the model's own slow query: that one counts


def infra_reason(*texts) -> str | None:
    for t in texts:
        low = (t or "").lower()
        if any(m in low for m in MODEL_FAULTS):
            continue
        if any(p in low for p in INFRA_PATTERNS) or HTTP_GATEWAY.search(low):
            return (t or "")[:200]
    return None


QUESTION_TIMEOUT_S = 900  # a call that never returns (LLM or Jeen) must not hold a run forever


async def preflight(connection_ids) -> list[str]:
    """One SELECT 1 per connection; returns the failures (empty = every database answers)."""
    problems = []
    for cid in sorted(set(connection_ids)):
        try:
            await _jeen("SELECT 1 AS ok", cid, 1)
        except Exception as e:
            problems.append(f"connection {cid}: {str(e).split('failed: ', 1)[-1][:200]}")
    return problems


def mark_infra_draft(d: dict) -> None:
    reason = infra_reason(d.get("draft_error"), d.get("draft_score_error"))
    if reason:
        d["infra_error"] = reason


def mark_infra(rec: dict) -> None:
    reason = infra_reason(rec.get("error"), rec.get("score_error"), *(r.get("error_text") for r in rec.get("rounds") or []))
    if reason:  # takes precedence over a rate-limit failure caused by retrying a broken database
        rec["infra_error"] = reason


# ── stages ────────────────────────────────────────────────────────────────────

def _question(case: dict) -> str:
    ev = (case.get("evidence") or "").strip()
    return f"{case['question']}\nHint: {ev}" if ev else case["question"]


async def draft(case: dict, base_flags: dict) -> dict:
    tokens = TokenCounter()
    cfg = {"callbacks": [tokens], "configurable": {"thread_id": f"eval-{uuid.uuid4()}"}}
    state: dict = {"user_query": _question(case), "connection_id": case["connection_id"], "non_interactive": True,
                   "execution_mode": "default", "locations_dict": {}}
    started = time.time()
    try:
        state.update(await init_flags_node(state, cfg))
        state["runtime_flags"] = {**(state.get("runtime_flags") or {}), **base_flags}
        for node in (init_skills_node, extractor_node, schema_explorer_node, query_builder_node):
            # through a Runnable, so the token counter reaches LLM calls the node makes without passing config on
            name = node.__name__.removesuffix("_node")
            out = await RunnableLambda(node, name=name).ainvoke(state, {**cfg, "metadata": {"langgraph_node": name}})
            out.pop("execution_path", None)
            state.update(out)
        result = {"draft_sql": state.get("sql_query") or "", "draft_error": None}
    except Exception as e:
        result = {"draft_sql": "", "draft_error": f"{type(e).__name__}: {str(e)[:300]}"}
    keep = ("user_query", "connection_id", "jeen_catalog", "locations_dict", "query_enrichments",
            "location_wkt_instruction", "loaded_skills", "runtime_flags")
    result.update(draft_seconds=round(time.time() - started, 1), draft_tokens=tokens.calls,
                  draft_peak_tokens_per_minute=peak_per_minute(tokens.history), rate_limited=tokens.limited,
                  state={k: state.get(k) for k in keep})
    if tokens.limited:  # the question fails: its first SQL already went over the per-minute limit
        result.update(draft_error=result["draft_error"] or "rate limit", draft_correct=False,
                      draft_correct_strict=False, draft_score_error="rate limit")
        return result
    if result["draft_sql"]:
        sc = await score(drop_agent_limit(result["draft_sql"]), case["gold_sql"], case["connection_id"])
        result.update(draft_correct=sc["correct"], draft_correct_strict=sc["correct_strict"],
                      draft_score_error=sc["score_error"])
    else:
        result.update(draft_correct=False, draft_correct_strict=False, draft_score_error=result["draft_error"])
    return result


def _replayed_draft(d: dict, at: float) -> list[tuple[float, int]]:
    """The first-SQL calls as (end time, tokens), moved so they end at `at`: the refiner runs right after them."""
    calls = [c for c in d.get("draft_tokens") or [] if not c.get("rejected") and "end" in c]
    if not calls:
        return []
    shift = at - max(c["end"] for c in calls)
    return [(c["end"] + shift, c["in"] + c["out"]) for c in calls]


async def refine(case: dict, d: dict, replay: bool = True) -> dict:
    """`replay`: the first SQL was written earlier (reused by a later setting), so its calls are moved to just before
    the refiner for the per-minute limit; otherwise they keep the times they really happened."""
    real = [(c["end"], c["in"] + c["out"]) for c in d.get("draft_tokens") or [] if not c.get("rejected") and "end" in c]
    tokens, rounds = TokenCounter(_replayed_draft(d, time.time()) if replay else real), []
    _rounds.set(rounds)
    state = {**d["state"], "sql_query": d["draft_sql"], "refinement_count": 0}
    cfg = {"callbacks": [tokens], "configurable": {"thread_id": f"eval-{uuid.uuid4()}"}}
    started = time.time()
    rec: dict = {}
    try:
        out = await refiner_graph.refiner_subgraph.ainvoke(state, cfg)
        rec.update(final_sql=out.get("sql_query") or "", satisfied=bool(out.get("is_satisfied")),
                   escalation=(out.get("escalation_reason") or "")[:200], error=None)
    except Exception as e:  # e.g. the LLM's context window overflowed
        rec.update(final_sql="", satisfied=False, escalation="", error=f"{type(e).__name__}: {str(e)[:300]}")
    rec.update(seconds=round(time.time() - started, 1), rounds=rounds, tokens=tokens.calls,
               rate_limited=tokens.limited, peak_tokens_per_minute=peak_per_minute(tokens.history))
    if tokens.limited:  # failed on the limit, whatever the pipeline did with the error
        rec.update(correct=False, correct_strict=False, score_error="rate limit", error=rec["error"] or "rate limit")
        return rec
    if rec["final_sql"]:
        rec.update(await score(drop_agent_limit(rec["final_sql"]), case["gold_sql"], case["connection_id"]))
    else:
        rec.update(correct=False, correct_strict=False, score_error=rec["error"] or "no SQL")
    return rec


# ── reporting ─────────────────────────────────────────────────────────────────

def _limit(rows: int | None) -> int:
    """Rows a setting can show: its limit, or everything Jeen returns (at most 1000)."""
    return min(rows, JEEN_CAP) if rows is not None else JEEN_CAP


def _refiner_in(rec: dict) -> list[int]:
    return [c["in"] for c in rec["tokens"] if c["node"] == "agent"]


def sanity(cases: list[dict], results: dict, configs: dict) -> list[str]:
    issues = []
    for c in cases:
        for name, rows in configs.items():
            rec = results[c["id"]].get(name)
            if not rec:
                continue
            lim = _limit(rows)
            for i, r in enumerate(rec["rounds"]):
                if r["error"] or r["total_rows"] is None or r["rows_shown"] < 0:
                    continue
                want = min(r["total_rows"], lim)
                if r["rows_shown"] != want:
                    issues.append(f"{c['id']} {name} round {i + 1}: total {r['total_rows']} rows, limit {lim}, "
                                  f"shown {r['rows_shown']} (expected {want})")
            if rec["rounds"] and not _refiner_in(rec) and not rec.get("rate_limited"):
                issues.append(f"{c['id']} {name}: refiner ran but no token usage was recorded")
        # rounds that ran the same SQL under two settings: where the smaller limit cut rows, its refiner prompt must be
        # smaller (fewer characters and fewer tokens); where it didn't, the Data Sample must be identical in size
        names = sorted(configs, key=lambda n: _limit(configs[n]))
        for small, big in zip(names, names[1:]):
            a, b = results[c["id"]].get(small), results[c["id"]].get(big)
            if not (a and b):
                continue
            ta, tb = _refiner_in(a), _refiner_in(b)
            for i, ra in enumerate(a["rounds"]):
                for j, rb in enumerate(b["rounds"]):
                    if ra["error"] or rb["error"] or not ra.get("sql") or ra["sql"] != rb.get("sql"):
                        continue
                    cut = (ra["total_rows"] or 0) > _limit(configs[small])
                    if cut and ra["data_chars"] >= rb["data_chars"]:
                        issues.append(f"{c['id']}: same SQL, {ra['total_rows']} rows, but {small} showed "
                                      f"{ra['data_chars']} chars vs {big} {rb['data_chars']}")
                    if cut and i < len(ta) and j < len(tb) and ta[i] >= tb[j]:
                        issues.append(f"{c['id']}: same SQL, {ra['total_rows']} rows, but {small} used {ta[i]} "
                                      f"prompt tokens vs {big} {tb[j]} — the limit didn't shrink the prompt")
                    if not cut and ra["data_chars"] != rb["data_chars"]:
                        issues.append(f"{c['id']}: same SQL, {ra['total_rows']} rows (under both limits), but the "
                                      f"Data Sample differs: {ra['data_chars']} vs {rb['data_chars']} chars")
                    break
    return issues


def _pct(k: int, n: int) -> str:
    return f"{k}/{n} ({100 * k / n:.1f}%)" if n else "-"


def token_rate_report(cases: list[dict], drafts: dict, results: dict, configs: dict, limit: int | None) -> str:
    """Per setting: questions that failed on the per-minute limit, and each question's peak tokens per minute."""
    lines = [f"\n\n== token rate per question (input + output, any 60 seconds; limit: {limit or 'none'})",
             f"{'setting':14}{'failed: limit':>15}{'peak max':>11}{'peak median':>13}{'over 80%':>10}"
             f"{'largest call':>14}{'calls/question':>16}"]
    for name in ["draft"] + list(configs):
        if name == "draft":
            recs = [drafts[c["id"]] for c in cases]
            peaks = [r.get("draft_peak_tokens_per_minute", 0) for r in recs]
            calls = [r.get("draft_tokens") or [] for r in recs]
        else:
            recs = [results[c["id"]][name] for c in cases if name in results[c["id"]]]
            peaks = [r.get("peak_tokens_per_minute", 0) for r in recs if r.get("tokens")]
            calls = [r.get("tokens") or [] for r in recs]
        if not recs:
            continue
        failed = sum(bool(r.get("rate_limited")) for r in recs)
        largest = max((c["in"] for cs in calls for c in cs), default=0)
        near = sum(p > 0.8 * limit for p in peaks) if limit else 0
        lines.append(f"{('first SQL' if name == 'draft' else name):14}{failed:>15}{max(peaks, default=0):>11}"
                     f"{int(statistics.median(peaks)) if peaks else 0:>13}{near:>10}{largest:>14}"
                     f"{statistics.mean(len(cs) for cs in calls):>16.1f}")
    lines.append("  peak = the question's most tokens in 60 s, first-SQL calls included for the refiner settings")
    return "\n".join(lines)


def report(cases: list[dict], drafts: dict, results: dict, configs: dict) -> str:
    lines = []
    groups = [("all", cases)] + [(f"split={s}", [c for c in cases if c.get("split") == s])
                                 for s in sorted({c.get("split") for c in cases if c.get("split")})]
    for gname, gcases in groups:
        if not gcases:
            continue
        lines.append(f"\n== {gname} ({len(gcases)} questions)")
        lines.append(f"{'setting':14}{'accuracy':>18}{'strict':>8}{'mean s':>9}{'rounds':>8}{'refiner tok in':>16}"
                     f"{'tok out':>9}{'max rows shown':>16}{'errors':>8}")
        dk = sum(drafts[c["id"]]["draft_correct"] for c in gcases)
        dks = sum(bool(drafts[c["id"]].get("draft_correct_strict")) for c in gcases)
        lines.append(f"{'draft only':14}{_pct(dk, len(gcases)):>18}{100 * dks / len(gcases):>7.1f}%"
                     f"{statistics.mean(drafts[c['id']]['draft_seconds'] for c in gcases):>9.1f}")
        for name in configs:
            recs = [results[c["id"]][name] for c in gcases if name in results[c["id"]]]
            if not recs:
                continue
            k = sum(r["correct"] for r in recs)
            tin = sum(sum(_refiner_in(r)) for r in recs) / len(recs)
            tout = sum(sum(t["out"] for t in r["tokens"] if t["node"] == "agent") for r in recs) / len(recs)
            shown = max((x["rows_shown"] for r in recs for x in r["rounds"]), default=0)
            ks = sum(bool(r.get("correct_strict")) for r in recs)
            lines.append(f"{name:14}{_pct(k, len(recs)):>18}{100 * ks / len(recs):>7.1f}%"
                         f"{statistics.mean(r['seconds'] for r in recs):>9.1f}"
                         f"{statistics.mean(len(r['rounds']) for r in recs):>8.2f}{tin:>16.0f}{tout:>9.0f}"
                         f"{shown:>16}{sum(bool(r['error']) for r in recs):>8}")
    names = list(configs)
    for b in names[1:]:  # every setting against the first one
        a = names[0]
        both = [c for c in cases if a in results[c["id"]] and b in results[c["id"]]]
        only_a = [c["id"] for c in both if results[c["id"]][a]["correct"] and not results[c["id"]][b]["correct"]]
        only_b = [c["id"] for c in both if results[c["id"]][b]["correct"] and not results[c["id"]][a]["correct"]]
        lines.append(f"\npaired: right only with {a}: {len(only_a)} {only_a[:20]}")
        lines.append(f"        right only with {b}: {len(only_b)} {only_b[:20]}")
        over = [c for c in both if any((x["total_rows"] or 0) > _limit(configs[b]) or (x["total_rows"] or 0) > _limit(configs[a])
                                       for x in results[c["id"]][a]["rounds"] + results[c["id"]][b]["rounds"])]
        lines.append(f"questions where some refiner round had more rows than the smaller limit: {len(over)}")
        for name in (a, b):
            if over:
                k = sum(results[c["id"]][name]["correct"] for c in over)
                tin = sum(sum(_refiner_in(results[c["id"]][name])) for c in over) / len(over)
                lines.append(f"  {name:12} on those: {_pct(k, len(over))}, refiner prompt tokens/question {tin:.0f}")
    return "\n".join(lines)


# ── main ──────────────────────────────────────────────────────────────────────

def describe_settings(configs: dict) -> dict:
    """What each setting means in rows: the refiner's limit and the most rows it can really be shown."""
    out = {}
    for name, rows in configs.items():
        seen = _limit(rows)
        if rows is None or rows >= JEEN_CAP:
            text = (f"{name}: the refiner is shown every row of a result, at most {JEEN_CAP} "
                    f"(Jeen's run_query cap), so in practice a limit of {JEEN_CAP}")
        else:
            text = f"{name}: the refiner is shown only the first {rows} rows of each result"
        out[name] = {"refiner_preview_rows": rows, "rows_refiner_can_see_at_most": seen, "meaning": text}
    return out


def parse_setting(s: str) -> tuple[str, int | None]:
    """NAME=ROWS, ROWS a number or "all" (no limit)."""
    name, _, rows = s.partition("=")
    return name.strip(), None if rows.strip().lower() == "all" else int(rows)


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--cases", required=True)
    p.add_argument("--name", required=True, help="output folder name under benchmarks/results/")
    p.add_argument("--setting", action="append", required=True,
                   help="NAME=ROWS: refiner preview limit for one pass, ROWS a number or 'all' — e.g. limit50=50")
    p.add_argument("--split", help="only questions with this split")
    p.add_argument("--limit", type=int, help="only the first N questions (smoke test)")
    p.add_argument("--mode", choices=("slow", "fast"), default="slow",
                   help="slow: one question at a time, like the environment being simulated; fast: --concurrency at once "
                        "(only where that is allowed). The per-minute limit is per question, so both apply the same rule")
    p.add_argument("--concurrency", type=int, default=3, help="questions at once in --mode fast")
    p.add_argument("--tokens-per-minute", type=int,
                   help="fail a question whose LLM calls (input + output) go over this in any 60 seconds, e.g. 150000")
    p.add_argument("--rescore", action="store_true", help="re-score the saved SQL of this run (no LLM calls) and report")
    p.add_argument("--strip-agent-limit", action="store_true",
                   help=f"remove the agent's own outer LIMIT (>= {STRIP_FROM}) before running and scoring its SQL")
    args = p.parse_args()
    global _strip_agent_limit, _tpm_limit
    _strip_agent_limit, _tpm_limit = args.strip_agent_limit, args.tokens_per_minute

    cases = json.loads(pathlib.Path(args.cases).read_text())
    cases = [c for c in cases if c.get("gold_sql") and not c.get("exclude") and not c.get("gold_error")]
    if args.split:
        cases = [c for c in cases if c.get("split") == args.split]
    cases = cases[: args.limit] if args.limit else cases
    for c in cases:
        c["id"] = str(c["id"])
    configs = dict(parse_setting(s) for s in args.setting)
    base = {"SQL_EXECUTION_BACKEND": "jeen"}

    out = HERE / "results" / args.name
    out.mkdir(parents=True, exist_ok=True)
    draft_file, res_file = out / "drafts.json", out / "results.json"
    drafts = json.loads(draft_file.read_text()) if draft_file.exists() else {}
    results = collections.defaultdict(dict, json.loads(res_file.read_text()) if res_file.exists() else {})
    if not args.rescore:  # questions that hit an infrastructure error last time are run again
        retry = {cid for cid, d in drafts.items() if d.get("infra_error")}
        for cid in retry:
            drafts.pop(cid)
            results.pop(cid, None)
        for cid in list(results):
            for name in [n for n, r in results[cid].items() if r.get("infra_error")]:
                results[cid].pop(name)
                retry.add(cid)
        if retry:
            print(f"retrying {len(retry)} question(s) that hit an infrastructure error last time", flush=True)
    sem, lock = asyncio.Semaphore(args.concurrency if args.mode == "fast" else 1), asyncio.Lock()
    done = [0]

    async def save():
        async with lock:
            draft_file.write_text(json.dumps(drafts, default=str))
            res_file.write_text(json.dumps(results, default=str))

    async def one(c, name):
        """One question end to end: its first SQL (unless an earlier setting of this run wrote it), then the refiner."""
        async with sem:
            cid = c["id"]
            fresh = cid not in drafts
            if fresh:
                try:
                    drafts[cid] = await asyncio.wait_for(draft(c, base), QUESTION_TIMEOUT_S)
                    mark_infra_draft(drafts[cid])
                except asyncio.TimeoutError:
                    drafts[cid] = {"draft_sql": "", "draft_error": f"timed out after {QUESTION_TIMEOUT_S}s",
                                   "infra_error": f"timed out after {QUESTION_TIMEOUT_S}s", "draft_correct": False,
                                   "draft_seconds": QUESTION_TIMEOUT_S, "draft_tokens": [], "state": {}}
                await save()
            d = drafts[cid]
            if name not in results[cid] and d["draft_sql"] and not d.get("rate_limited") and not d.get("infra_error"):
                try:
                    results[cid][name] = await asyncio.wait_for(refine(c, d, replay=not fresh), QUESTION_TIMEOUT_S)
                    mark_infra(results[cid][name])
                except asyncio.TimeoutError:
                    results[cid][name] = {"final_sql": "", "correct": False, "seconds": QUESTION_TIMEOUT_S, "rounds": [],
                                          "tokens": [], "error": f"timed out after {QUESTION_TIMEOUT_S}s",
                                          "infra_error": f"timed out after {QUESTION_TIMEOUT_S}s", "satisfied": False}
                await save()
            done[0] += 1
            r = results[cid].get(name)
            if r:
                print(f"[{name} {done[0]}/{len(cases)}] {cid}: draft {'✔' if drafts[cid]['draft_correct'] else '✘'} | "
                      f"{'✔' if r['correct'] else '✘'} {r['seconds']}s rows {[x['total_rows'] for x in r['rounds']]}",
                      flush=True)

    started = time.time()
    if not args.rescore:
        problems = await preflight(c["connection_id"] for c in cases)
        if problems:
            print("not starting: the database isn't reachable\n  " + "\n  ".join(problems), flush=True)
            raise SystemExit(2)
    if args.rescore:
        async def rescore(c):
            async with sem:
                cid = str(c["id"])
                d = drafts.get(cid)
                if not d:
                    return
                if d["draft_sql"] and not d.get("rate_limited"):
                    sc = await score(drop_agent_limit(d["draft_sql"]), c["gold_sql"], c["connection_id"])
                    d.update(draft_correct=sc["correct"], draft_correct_strict=sc["correct_strict"],
                             draft_score_error=sc["score_error"])
                for rec in results.get(cid, {}).values():
                    if rec.get("final_sql") and not rec.get("rate_limited"):
                        rec.update(await score(drop_agent_limit(rec["final_sql"]), c["gold_sql"], c["connection_id"]))
        await asyncio.gather(*(rescore(c) for c in cases))
        cases = [c for c in cases if c["id"] in drafts]
    else:
        for name, rows in configs.items():  # one setting at a time: the limit is a module constant
            refiner.REFINER_PREVIEW_ROWS = rows
            done[0] = 0
            await asyncio.gather(*(one(c, name) for c in cases))
    for c in cases:  # questions whose draft failed count as wrong for every setting
        for name in configs:
            results[c["id"]].setdefault(name, {"final_sql": "", "correct": False, "seconds": 0, "rounds": [],
                                               "tokens": [], "error": drafts[c["id"]]["draft_error"], "satisfied": False,
                                               "rate_limited": bool(drafts[c["id"]].get("rate_limited"))})
    await save()

    infra = {c["id"] for c in cases if drafts.get(c["id"], {}).get("infra_error")
             or any(r.get("infra_error") for r in results[c["id"]].values())}
    all_cases, cases = cases, [c for c in cases if c["id"] not in infra]
    info = {
        "settings": describe_settings(configs),
        "rules": {"tokens_per_minute_per_question": _tpm_limit, "agent_outer_limit_removed": _strip_agent_limit,
                  "mode": args.mode, "concurrency": args.concurrency if args.mode == "fast" else 1,
                  "llm_temperature": 0.0, "sql_backend": "jeen (run_query on the question's connection)"},
        "cases_file": str(args.cases), "questions": len(all_cases), "finished": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    (out / "run_info.json").write_text(json.dumps(info, indent=1))
    header = "== settings\n" + "\n".join(f"  {v['meaning']}" for v in info["settings"].values())
    header += (f"\n== rules: {_tpm_limit or 'no'} tokens per minute per question | agent's own LIMIT "
               f"{'removed' if _strip_agent_limit else 'kept'} | mode {info['rules']['mode']} "
               f"(concurrency {info['rules']['concurrency']})")
    text = header + "\n" + report(cases, drafts, results, configs) + token_rate_report(cases, drafts, results, configs, _tpm_limit)
    if infra:
        text += (f"\n\ninfrastructure errors: {len(infra)} of {len(all_cases)} questions left out of every number above "
                 f"(re-run the same command to retry them): {sorted(infra)[:20]}")
    issues = sanity(cases, results, configs)
    text += f"\n\nsanity checks: {'all passed' if not issues else f'{len(issues)} problem(s)'}"
    text += "".join(f"\n  ✘ {i}" for i in issues[:50])
    text += f"\n\nwall time {datetime.timedelta(seconds=int(time.time() - started))}"
    print(text)
    (out / "report.txt").write_text(text + "\n")


if __name__ == "__main__":
    asyncio.run(main())
