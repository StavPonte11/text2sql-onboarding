"""
Binding the submitted answer to SQL that actually ran (final_result).

The model finishes by calling the `submit_answer` tool (ToolStrategy structured output).
AnswerVerificationMiddleware then binds it to evidence. `final_result.executed` says whether
the final SQL ran and the rows shown are Trino's — it does NOT mean the answer was checked
to be semantically correct.

- "matched":      answer.sql is a query that executed successfully in this turn (answers_with: the same SQL,
                  sqlglot-normalised, or one that differs only in its outer LIMIT and provably returns the
                  same rows) -> the result is that execution's: up to RESULT_MAX_ROWS rows and its total row
                  count (every execution keeps them, while the model saw at most CONTEXT_MAX_ROWS)
- "not_executed": the SQL never ran in this turn (SubmitApprovalMiddleware refuses such a submission,
                  so this only marks a broken invariant)
- "clarification": the model asked a clarifying question instead of answering
                  (only possible when DEEP_AGENT_CLARIFICATIONS_ENABLED is on)

The result table shown to users is always built from Trino rows, never from model text.
"""

from typing import Any, Literal

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from agent.utils.query_result import result_view
from agent.utils.sql import clean_sql, normalize_sql
from core.trino import TrinoExecutionResult
from deep_agent.answer.schema import SubmitAnswer

VerificationStatus = Literal["matched", "not_executed", "clarification", "no_answer"]


def executed_query_record(submitted_sql: str, executed_sql: str, res: TrinoExecutionResult) -> dict[str, Any]:
    """State entry for one successful execution (see DeepAgentRuntimeState.executed_queries): the SQL and its
    result as the user would get it (up to RESULT_MAX_ROWS rows, total_rows, total_rows_exact, query_id)."""
    return {"submitted_sql": clean_sql(submitted_sql), "executed_sql": executed_sql, **result_view(res)}


_NO_LIMIT = object()  # the outer LIMIT can't be compared (FETCH ... WITH TIES / PERCENT, a non-literal count)


def split_limit(sql: str | None) -> tuple[str | None, Any]:
    """(normalised SQL without its outer LIMIT / FETCH FIRST, that row count: None = none, _NO_LIMIT = not comparable).

    Only the outermost row limit is split off: an OFFSET, or a LIMIT inside a CTE or subquery, stays part of the SQL.
    """
    if not sql:
        return None, _NO_LIMIT
    try:
        tree = sqlglot.parse_one(clean_sql(sql), read="trino")
    except SqlglotError:
        return None, _NO_LIMIT
    if tree is None:
        return None, _NO_LIMIT
    limit = tree.args.get("limit")
    count = None
    if isinstance(limit, exp.Limit):
        count = limit.expression
    elif isinstance(limit, exp.Fetch):
        options = limit.args.get("limit_options")
        if options is not None and (options.args.get("with_ties") or options.args.get("percent")):
            return None, _NO_LIMIT
        count = limit.args.get("count")
        if count is None:  # FETCH FIRST ROWS ONLY: one row in Trino
            count = exp.Literal.number(1)
    elif limit is not None:
        return None, _NO_LIMIT
    rows = None
    if count is not None:
        if not (isinstance(count, exp.Literal) and not count.is_string):
            return None, _NO_LIMIT
        try:
            rows = int(count.this)
        except ValueError:  # e.g. LIMIT 1.5
            return None, _NO_LIMIT
    body = tree.copy()
    body.set("limit", None)
    return body.sql(dialect="trino", comments=False), rows


def _same_rows(sql: str, record: dict[str, Any]) -> bool:
    """`sql` differs from the executed SQL only in its outer LIMIT, and the recorded result proves both return the
    same rows: the execution's LIMIT cut nothing (it returned fewer rows than it allowed) and `sql`'s LIMIT, if
    any, keeps all of them. A cut result (or a count that stopped at ROW_COUNT_LIMIT) proves nothing."""
    body, limit = split_limit(sql)
    ran_body, ran_limit = split_limit(record["executed_sql"])
    if body is None or body != ran_body or _NO_LIMIT in (limit, ran_limit) or not record.get("total_rows_exact"):
        return False
    total = record["total_rows"]
    ran_whole = ran_limit is None or total < ran_limit
    return ran_whole and (limit is None or limit >= total)


def answers_with(sql: str | None, record: dict[str, Any]) -> bool:
    """`sql` returns exactly the rows recorded for this execution: the same SQL (normalised), or one that differs
    only in its outer LIMIT with provably the same rows (_same_rows). Decides "it ran" and which review applies."""
    if not sql:
        return False
    target = normalize_sql(sql)
    if target in (normalize_sql(record["submitted_sql"]), normalize_sql(record["executed_sql"])):
        return True
    return _same_rows(sql, record)


def match_execution(answer_sql: str, executed: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The latest execution this turn whose rows `answer_sql` returns (answers_with), else None."""
    for record in reversed(executed):
        if answers_with(answer_sql, record):
            return record
    return None


def differs_only_in_limit(sql: str, executed: list[dict[str, Any]]) -> bool:
    """A query that differs from `sql` only in its outer LIMIT ran this turn (but with different rows)."""
    body, _ = split_limit(sql)
    return body is not None and any(split_limit(r["executed_sql"])[0] == body for r in executed)


def _result_view(record: dict[str, Any]) -> dict[str, Any]:
    return {k: record[k] for k in ("columns", "rows", "total_rows", "total_rows_exact", "query_id")}


def verify_answer(answer: Any, executed: list[dict[str, Any]]) -> dict[str, Any]:
    """Build `final_result` from the structured answer and the run's successful executions."""
    if not isinstance(answer, SubmitAnswer):
        return {"status": "no_answer", "executed": False, "answer": None, "sql": None, "result": None, "error": None}

    base = {"answer": answer.model_dump(), "error": None}
    if getattr(answer, "needs_clarification", None) or not answer.sql:
        return {**base, "status": "clarification", "executed": False, "sql": None, "result": None}

    record = match_execution(answer.sql, executed)
    if record is None:
        return {**base, "status": "not_executed", "executed": False, "sql": clean_sql(answer.sql), "result": None,
                "error": "the submitted SQL did not run in this turn"}
    # The SQL the model submitted (and the reviewer approved), with the rows of the run that returns them
    return {**base, "status": "matched", "executed": True, "sql": clean_sql(answer.sql), "result": _result_view(record)}


_VERDICTS = {"pass": "passed", "fail": "failed", "disputed": "disputed"}


def validation_summary(records: list[dict[str, Any]] | None, final_sql: str | None = None,
                       final_record: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """The review outcome of the final answer, from this turn's review records (None = review off).

    verdict: the latest record for the final SQL — passed | disputed (the agent submitted a failed SQL with a
    justification) | failed | not_validated (no review of the final SQL, checks still pending, review limit,
    or the review errored).
    rounds: reviews this turn (any SQL).
    A review of a SQL that returns the same rows as the final one (answers_with final_record) is a review of it.
    """
    if records is None:
        return None
    rounds = sum(1 for r in records if r["verdict"] in ("pass", "fail", "needs_check"))
    summary = {"verdict": "not_validated", "rounds": rounds, "issues": [], "response": None, "reason": None,
               "reviewed_final_sql": False}
    target = normalize_sql(final_sql)
    relevant = [r for r in records if target is not None and (
        r.get("sql") == target or (final_record is not None and answers_with(r.get("sql"), final_record)))]
    if not relevant:
        return {**summary, "reason": "no review of the final SQL"}
    last = relevant[-1]
    if last["verdict"] == "needs_check":
        return {**summary, "reviewed_final_sql": True, "reason": "checks were requested and not reviewed again"}
    return {**summary, "verdict": _VERDICTS.get(last["verdict"], "not_validated"), "issues": last.get("issues") or [],
            "response": last.get("response"), "reason": last.get("reason"), "reviewed_final_sql": True}
