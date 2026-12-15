"""
Middleware around the final answer:

- AnswerRecoveryMiddleware      answer written as JSON text instead of a submit_answer call -> the real call
- SubmitReminderMiddleware      the model stopped without its submit call -> one reminder per turn
                                (these two are the submit fallback; off in training mode)
- SubmitApprovalMiddleware      submit_answer is accepted only for SQL that ran this turn and that the
                                semantic-validator passed (or that the agent disputes); it checks records, it
                                doesn't judge
- AnswerVerificationMiddleware  each turn starts clean; invalid submissions are retried; at the end of
                                the turn the answer is verified (deep_agent.answer.verification) -> final_result
"""

import asyncio
import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse, hook_config
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from pydantic import BaseModel

from deep_agent.answer.schema import ANSWER_RECEIVED, TOOL_NAME, last_submission
from deep_agent.answer.verification import (
    answers_with,
    find_execution,
    normalize_sql,
    record_id,
    validation_summary,
    verify_answer,
)
from deep_agent.context import REMINDER_NAME, current_turn
from deep_agent.middleware.repeat_guard import NOT_RUN_AGAIN_PREFIX

logger = logging.getLogger(__name__)


RECOVERED_FLAG = "deep_agent_recovered_answer"
_FENCED_JSON = re.compile(r"^```(?:json)?\s*(\{.*\})\s*```$", re.DOTALL)


def _answer_from_text(text: str, schema: type[BaseModel]) -> tuple[dict, BaseModel] | None:
    """The message text as a valid final answer (a JSON object that passes the answer schema), else None."""
    body = text.strip()
    fenced = _FENCED_JSON.match(body)
    if fenced:
        body = fenced.group(1)
    if not (body.startswith("{") and body.endswith("}")):
        return None
    try:
        args = json.loads(body)
        return args, schema(**args)
    except (ValueError, TypeError):
        return None


class AnswerRecoveryMiddleware(AgentMiddleware):
    """Recover a final answer the model wrote as text instead of calling submit_answer.

    With gpt-oss behind the configured OpenAI-compatible server, forced tool choice is not always
    honoured late in a run: the model sometimes writes the submit_answer JSON as plain text
    (finish_reason "tool_calls", no parsed tool call). LangChain then sees no tool call and the run
    ends without an answer. When — and only when — the text is a JSON object that validates against
    the answer schema, this turns it into the same result a real submit_answer call produces (the
    tool call, its tool message and `structured_response`), marked with RECOVERED_FLAG.
    Anything else is left untouched.
    """

    def _recover(self, request: ModelRequest, response: ModelResponse) -> ModelResponse:
        schema = getattr(request.response_format, "schema", None)
        if response.structured_response is not None or schema is None or not response.result:
            return response
        output = response.result[-1]
        if not isinstance(output, AIMessage) or output.tool_calls:
            return response
        parsed = _answer_from_text(output.text, schema)
        if parsed is None:
            return response
        args, answer = parsed
        call_id = f"recovered_{uuid.uuid4().hex[:12]}"
        logger.warning("Recovered a final answer the model wrote as text instead of a submit_answer call")
        repaired = AIMessage(
            content="",
            tool_calls=[{"name": schema.__name__, "args": args, "id": call_id, "type": "tool_call"}],
            additional_kwargs={**output.additional_kwargs, RECOVERED_FLAG: True},
            response_metadata=output.response_metadata,
            usage_metadata=output.usage_metadata,
            id=output.id,
            name=output.name,
        )
        tool_message = ToolMessage(content=ANSWER_RECEIVED, tool_call_id=call_id, name=schema.__name__)
        return ModelResponse(result=[*response.result[:-1], repaired, tool_message], structured_response=answer)

    def wrap_model_call(self, request: ModelRequest, handler: Callable[[ModelRequest], ModelResponse]) -> ModelResponse:
        return self._recover(request, handler(request))

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelResponse:
        return self._recover(request, await handler(request))


class SubmitReminderMiddleware(AgentMiddleware):
    """Send the model back when it stops without calling its submit tool — once per stretch of work.

    The configured model server sometimes ends a run with plain text instead of the forced
    submit call (and AnswerRecoveryMiddleware can only rescue text that is valid JSON for the
    schema). The work is then lost — e.g. a reviewer that found a real problem but never
    returned its verdict. A reminder (a message named REMINDER_NAME, not counted as the
    user's words) asks for the submit call.

    A turn can reach "now submit" more than once (before a review and after it, after a refused submit), so
    another reminder is sent when the model has done real work since the last one: a tool call other than the
    submit tool that ran (a call sent with submit_answer is answered "not run" and isn't work either). A refused
    submit isn't progress, so prose → reminder → refused submit → prose ends the run
    as before, and the reminders stay bounded by the run's tool calls.

    Declining ends the run explicitly ("end"): an agent whose only tool is its submit tool (the reviewer) would
    otherwise be sent back to the model by LangChain until a structured answer comes. After a failed review the
    reminder says what to do with it (fix, or submit with a reason) instead of only asking for the call.
    """

    def __init__(self, tool_name: str) -> None:
        super().__init__()
        self.tool_name = tool_name

    def _reminder(self, state) -> str:
        reviews = state.get("semantic_validations") or []
        if self.tool_name == TOOL_NAME and reviews and reviews[-1].get("verdict") == "fail":
            return (f"You stopped without calling `{self.tool_name}`, after the semantic-validator failed your SQL. "
                    "Fix the SQL for the issues it found (run it, then submit the new run's execution_id — it is reviewed "
                    f"again), or — if you are sure it is right — call `{self.tool_name}` with the same execution_id and "
                    "`validation_response` explaining why.")
        return (f"You stopped without calling `{self.tool_name}`. Your work is delivered only through "
                f"`{self.tool_name}` — call it now with your result.")

    @hook_config(can_jump_to=["model", "end"])
    def after_model(self, state, runtime) -> dict[str, Any] | None:
        messages = state.get("messages") or []
        last = messages[-1] if messages else None
        if not isinstance(last, AIMessage) or last.tool_calls or state.get("structured_response") is not None:
            return None
        turn = current_turn(messages)
        reminded = [i for i, m in enumerate(turn) if getattr(m, "name", None) == REMINDER_NAME]
        if reminded and not any(isinstance(m, ToolMessage) and m.name != self.tool_name
                                and m.text not in (SKIPPED_WITH_SUBMIT, SKIPPED_ANSWERED)  # not run: no work
                                and not m.text.startswith(NOT_RUN_AGAIN_PREFIX)
                                or _carries_review(m)  # a review run inside submit_answer is work
                                for m in turn[reminded[-1] + 1:]):
            return {"jump_to": "end"}  # reminded, and no work done since: end, don't loop
        return {"messages": [HumanMessage(self._reminder(state), name=REMINDER_NAME)], "jump_to": "model"}

    @hook_config(can_jump_to=["model", "end"])
    async def aafter_model(self, state, runtime) -> dict[str, Any] | None:
        return self.after_model(state, runtime)


def _carries_review(message) -> bool:
    """A submit refusal that reports a review (failed, or asking for checks) — the review was real work."""
    return isinstance(message, ToolMessage) and message.name == TOOL_NAME and message.text.startswith(
        ("Not submitted: the semantic-validator failed", "Not submitted: the semantic-validator asks"))


def submit_fallback(tool_name: str, strict: bool = False) -> list[AgentMiddleware]:
    """Recovery + reminder for a model that doesn't call its submit tool — none when strict (training mode)."""
    if strict:
        return []
    return [AnswerRecoveryMiddleware(), SubmitReminderMiddleware(tool_name)]


NOT_REVIEWED = ("Not submitted: the semantic-validator has not reviewed this run's SQL. Send it to the "
                "semantic-validator (task) — the SQL in a ```sql block and your assumptions as '- ' lines — and submit "
                "its execution_id after a pass.")
_LISTED_RUNS = 8  # the latest runs listed when an unknown execution_id is submitted


def _unknown_execution_text(exec_id: str, executed: list[dict[str, Any]]) -> str:
    """Refusal for an execution_id no run of this turn has: which ids exist, so the agent can pick the right one."""
    if not executed:
        return ("Not submitted: no query has run successfully in this turn. Run the SQL that answers the question "
                "with execute_trino_query, check its rows, then submit its execution_id.")
    runs = "\n".join(f"- {record_id(r)}: {' '.join(r['submitted_sql'].split())[:120]}" for r in executed[-_LISTED_RUNS:])
    return (f"Not submitted: no successful execute_trino_query run of this turn has execution_id \"{exec_id}\". "
            "Submit the execution_id from the result of the run whose rows answer the question (to answer with other "
            f"SQL, run it first). This turn's successful runs, latest last:\n{runs}")


def _checks_text(checks: list[str], auto: bool = False) -> str:
    listed = "\n".join(f"- {c}" for c in checks)
    then = ("then submit the same execution_id again — it is reviewed again and the review sees their results. "
            "Submitting it again without running them delivers the answer as not validated." if auto else
            "then ask the semantic-validator to review the SQL again (it will see the checks' results).")
    return ("Not submitted: the semantic-validator asks for these checks before it can decide:\n" f"{listed}\n\n"
            f"Run them with execute_trino_query, {then}")


def _failed_text(issues: list[dict[str, str]], auto: bool = False) -> str:
    listed = "\n".join(f"{n}. {i['problem']}\n   Evidence: {i['evidence']}" for n, i in enumerate(issues, 1))
    if not auto:
        return ("Not submitted: the semantic-validator failed this SQL:\n" f"{listed}\n\n"
                "Fix it (run it, have it reviewed, submit), or — if you are sure it is right — submit the same "
                "execution_id with `validation_response` explaining why.")
    return ("Not submitted: the semantic-validator failed this SQL:\n" f"{listed}\n\n"
            "Fix it (run the corrected SQL, then submit its execution_id — it is reviewed when you submit), or — if "
            "you are sure it is right — submit the same execution_id with `validation_response` explaining why. "
            "Submitting the same execution_id again without `validation_response` delivers it to the user as "
            "disputed, with these issues shown.")


_REVIEWED = ("pass", "fail", "needs_check")  # verdicts of a completed review
REVIEW_FAILED_TO_RUN = ("Not submitted: the semantic-validator was run on this SQL but returned no verdict. Submit the "
                        "same execution_id again to have it reviewed again.")
REVIEW_ERROR = ("Not submitted: the semantic-validator could not review this SQL (it failed to run). Submit the same "
                "execution_id again to have it reviewed.")
# A refusal names the review it reports (ToolMessage.artifact, not shown to the model), so a resubmission that
# changes nothing is recognised exactly
_REFUSED_FOR = "refused_for_review"
RESUBMITTED_UNCHANGED = "submitted again unchanged after the semantic-validator failed it"
_REVIEW_RUN_CONFIG = {"configurable": {"ls_agent_type": "subagent"}}  # as deepagents' `task` runs a subagent
_REVIEW_RAISED = "the review failed to run"

# Tool messages for the other calls in a message that also called submit_answer (never run).
SKIPPED_WITH_SUBMIT = ("Not run: it was sent in the same message as submit_answer, which must be called on its own. "
                       "Call it again if you still need it, and call submit_answer only after you have its result.")
SKIPPED_ANSWERED = "Not run: your answer was submitted in the same message."


def _other_calls(messages: list, submission: ToolMessage) -> list[dict[str, Any]]:
    """The other tool calls of the model message that holds this submit_answer call."""
    for message in reversed(messages):
        if isinstance(message, AIMessage) and any(c["id"] == submission.tool_call_id for c in message.tool_calls):
            return [c for c in message.tool_calls if c["name"] != submission.name]
    return []


class SubmitApprovalMiddleware(AgentMiddleware):
    """Accept submit_answer only when the run it names has both approvals.

    1. ran: the submission names a run by its execution_id — a successful execute_trino_query of this turn. The
       SQL is never retyped, so the answer is exactly what ran; an unknown id is refused with the turn's runs.
    2. reviewed (when review is required): the latest semantic-validator verdict for that run's SQL (or one
       returning the same rows, verification.answers_with) is a pass —
       or a fail and the agent gives `validation_response` (a dispute, recorded and shown to the user).
       With a reviewer (serving), SQL that wasn't reviewed is reviewed here, on submit; so is SQL whose review
       asked for checks once queries have run since (the new review sees their results).
       If DEEP_AGENT_VALIDATOR_MAX_ROUNDS reviews already ran this turn, the SQL is accepted as not validated.

    A refused submission's tool message says why and the model is sent back. No refusal repeats: submitting
    the same run again with nothing new delivers it — disputed after a fail, not validated after checks that
    weren't run — rather than looping on the same refusal.

    submit_answer must come alone. LangChain takes it inside the model step, so other tool calls in the same
    message would otherwise be dropped unanswered. They are never run, and each gets a tool message saying so:
    with an accepted answer the run ends (an extra query or review would be wasted); with a refused (or invalid)
    one the model is sent back and can call them again.
    """

    def __init__(self, require_review: bool, max_rounds: int | None = None, reviewer: Any = None) -> None:
        super().__init__()
        self.require_review = require_review
        self.max_rounds = max_rounds
        self.reviewer = reviewer  # set: a ran-but-unreviewed submission is reviewed here instead of refused
        self.auto = reviewer is not None

    @staticmethod
    def _refuse(submission: ToolMessage, reason: str, review: dict[str, Any] | None = None) -> dict[str, Any]:
        refusal = ToolMessage(content=reason, tool_call_id=submission.tool_call_id, name=submission.name,
                              id=submission.id,  # same id: replaces "Answer received."
                              artifact={_REFUSED_FOR: review["id"]} if review else None)
        return {"messages": [refusal], "structured_response": None, "jump_to": "model"}

    @staticmethod
    def _refused_before(state, review: dict[str, Any]) -> bool:
        """A submission this turn was already refused for this review — this one comes after it, with nothing new."""
        return any(isinstance(m, ToolMessage) and m.name == TOOL_NAME and (m.artifact or {}).get(_REFUSED_FOR) == review["id"]
                   for m in current_turn(state.get("messages") or []))

    @staticmethod
    def _submitted(state) -> tuple[Any, list[dict[str, Any]], dict[str, Any] | None]:
        """The submitted answer, this turn's successful runs, and the run it names (None: no such run)."""
        answer = state.get("structured_response")
        executed = (state.get("executed_queries") or [])[state.get("turn_execution_start") or 0:]
        return answer, executed, find_execution(getattr(answer, "execution_id", None), executed)

    @hook_config(can_jump_to=["model"])
    def after_model(self, state, runtime) -> dict[str, Any] | None:
        submission = last_submission(state.get("messages") or [])
        if submission is None:
            return None
        decision = self._decide(state, submission)
        if self.reviewer is not None and self._not_reviewed(decision):
            decision = self._after_review(state, submission, self._run_review(state))
        return self._with_other_calls(state, submission, decision)

    def _with_other_calls(self, state, submission: ToolMessage, decision: dict[str, Any] | None) -> dict[str, Any] | None:
        messages = state.get("messages") or []
        others = _other_calls(messages, submission)
        if not others:
            return decision
        accepted = (submission.text == ANSWER_RECEIVED and state.get("structured_response") is not None
                    and not (decision or {}).get("jump_to"))
        note = SKIPPED_ANSWERED if accepted else SKIPPED_WITH_SUBMIT
        skipped = [ToolMessage(content=note, tool_call_id=c["id"], name=c["name"]) for c in others]
        merged = {**(decision or {}), "messages": [*((decision or {}).get("messages") or []), *skipped]}
        if not accepted:
            merged["jump_to"] = "model"
        return merged

    def _decide(self, state, submission: ToolMessage) -> dict[str, Any] | None:
        """The approval checks for the submission: None = accepted (or not ours to judge), else the state update.

        Every refusal can be answered once: the agent changes something (another run, the checks, a dispute) and
        it is decided again, or it submits the same run again with nothing new — then it is delivered with an
        honest label (disputed after a fail, not validated after unrun checks) instead of the same refusal again.
        """
        answer, executed, record = self._submitted(state)
        if submission.text != ANSWER_RECEIVED or answer is None:
            return None
        if getattr(answer, "needs_clarification", None) or not answer.execution_id:
            return None
        if record is None:
            return self._refuse(submission, _unknown_execution_text(answer.execution_id, executed))
        sql = normalize_sql(record["submitted_sql"])
        records = list(state.get("semantic_validations") or [])
        reviews = [r for r in records if r["verdict"] in _REVIEWED
                   and (r.get("sql") == sql or answers_with(r.get("sql"), record))]
        latest = reviews[-1] if reviews else None
        failed = latest is not None and latest["verdict"] == "fail"
        dispute = (
            {"semantic_validations": [{"id": uuid.uuid4().hex, "verdict": "disputed", "sql": sql,
                                       "issues": latest["issues"], "response": answer.validation_response}]}
            if failed and getattr(answer, "validation_response", None) else None
        )
        if not self.require_review:
            return dispute  # on demand: submit is accepted either way; a disputed fail is still recorded
        if latest is not None and latest["verdict"] == "pass":
            return None
        if latest is not None and latest["verdict"] == "needs_check":
            if self.auto and len(executed) > latest.get("after_execution", len(executed)):
                return self._refuse(submission, NOT_REVIEWED)  # queries ran since the checks were asked: review again
            if self._refused_before(state, latest):
                return None  # submitted again without running them: delivered as not validated (checks pending)
            return self._refuse(submission, _checks_text(latest.get("checks") or [], self.auto), latest)
        if failed:
            if dispute:
                return dispute
            if self.auto and self._refused_before(state, latest):  # insists, unchanged: delivered as disputed
                return {"semantic_validations": [{"id": uuid.uuid4().hex, "verdict": "disputed", "sql": sql,
                                                  "issues": latest["issues"], "response": None,
                                                  "reason": RESUBMITTED_UNCHANGED}]}
            return self._refuse(submission, _failed_text(latest["issues"], self.auto), latest)
        done = sum(1 for r in records if r["verdict"] in _REVIEWED)
        if self.max_rounds is not None and done >= self.max_rounds:
            return {"semantic_validations": [{"id": uuid.uuid4().hex, "verdict": "skipped", "sql": sql, "issues": [],
                                              "reason": f"review limit reached ({self.max_rounds})"}]}
        return self._refuse(submission, NOT_REVIEWED)

    @staticmethod
    def _not_reviewed(decision: dict[str, Any] | None) -> bool:
        refusal = ((decision or {}).get("messages") or [None])[0]
        return isinstance(refusal, ToolMessage) and refusal.content == NOT_REVIEWED

    def _review_input(self, state) -> tuple[dict[str, Any], set]:
        """The reviewer's input for the submitted run's SQL — what `task` would send — and the review ids known so far."""
        answer, _, record = self._submitted(state)
        brief = (f"```sql\n{record['submitted_sql']}\n```\nAssumptions:\n"
                 + "\n".join(f"- {a}" for a in answer.assumptions or []))
        sub_state = {k: v for k, v in state.items() if k not in ("messages", "todos", "structured_response", "jump_to")}
        sub_state["messages"] = [HumanMessage(brief)]
        return sub_state, {r.get("id") for r in state.get("semantic_validations") or []}

    def _run_review(self, state) -> list[dict[str, Any]] | Exception:
        """Run the semantic-validator on the submission: its new review records, or the exception it raised."""
        sub_state, known = self._review_input(state)
        try:
            result = self.reviewer.invoke(sub_state, _REVIEW_RUN_CONFIG)
        except Exception as exc:  # noqa: BLE001 — a failed review must not end the agent's run
            logger.warning("Review on submit failed: %s", exc, exc_info=True)
            return exc
        return [r for r in result.get("semantic_validations") or [] if r.get("id") not in known]

    async def _arun_review(self, state) -> list[dict[str, Any]] | Exception:
        sub_state, known = self._review_input(state)
        try:
            result = await self.reviewer.ainvoke(sub_state, _REVIEW_RUN_CONFIG)
        except Exception as exc:  # noqa: BLE001 — a failed review must not end the agent's run
            logger.warning("Review on submit failed: %s", exc, exc_info=True)
            return exc
        return [r for r in result.get("semantic_validations") or [] if r.get("id") not in known]

    def _after_review(self, state, submission: ToolMessage, new: list[dict[str, Any]] | Exception) -> dict[str, Any]:
        """The decision once the review on submit ran (or failed to run)."""
        # A review of this SQL already failed this turn (raised, or ended without a verdict): failing again accepts the
        # answer as not validated, so a reviewer that keeps failing can't trap the agent in submit → fail → submit
        sql = normalize_sql(self._submitted(state)[2]["submitted_sql"])
        failed_before = any(r.get("verdict") == "error" and r.get("sql") == sql
                            for r in state.get("semantic_validations") or [])
        if isinstance(new, Exception):  # the reviewer raised (model error, timeout, ...)
            record = {"id": uuid.uuid4().hex, "verdict": "error", "sql": sql, "issues": [],
                      "reason": f"{_REVIEW_RAISED}: {type(new).__name__}: {new}"[:300]}
            if failed_before:
                return {"semantic_validations": [record]}
            return self._refuse(submission, REVIEW_ERROR) | {"semantic_validations": [record]}  # the agent resubmits
        reviewed = {**state, "semantic_validations": [*(state.get("semantic_validations") or []), *new]}
        decision = self._decide(reviewed, submission)
        decision = {**(decision or {}), "semantic_validations": [*new, *((decision or {}).get("semantic_validations") or [])]}
        if self._not_reviewed(decision):  # the reviewer ended without a verdict
            if failed_before:
                return {"semantic_validations": new}
            decision = self._refuse(submission, REVIEW_FAILED_TO_RUN) | {"semantic_validations": new}  # resubmit
        return decision

    @hook_config(can_jump_to=["model"])
    async def aafter_model(self, state, runtime) -> dict[str, Any] | None:
        submission = last_submission(state.get("messages") or [])
        if submission is None:
            return None
        decision = self._decide(state, submission)
        if self.reviewer is not None and self._not_reviewed(decision):
            decision = self._after_review(state, submission, await self._arun_review(state))
        return self._with_other_calls(state, submission, decision)


def _last_model_text(turn: list) -> str | None:
    """What the model last wrote this turn, when it ended without an answer (e.g. why it couldn't answer)."""
    for message in reversed(turn):
        if isinstance(message, AIMessage) and message.text.strip():
            return message.text.strip()
    return None


class AnswerVerificationMiddleware(AgentMiddleware):
    """Bind each turn's structured answer to SQL executed in that turn and its real rows.

    before_agent clears the previous turn's structured answer (it would otherwise be reported
    again on a turn that ends without a new one) and marks where this turn's executions start,
    so an answer can only match SQL that ran in its own turn.

    after_model sends the model back after an invalid submit_answer call (arguments that fail the
    schema). LangChain would retry on its own only while `structured_response` has never been set
    in the thread; from the first reset on, it ends the run instead.

    after_agent keeps the answer only as plain data in final_result and drops the pydantic object:
    checkpoints can't restore the dynamically built `submit_answer` class. A turn that ends without an answer
    keeps the model's last text as final_result["model_note"], so the user sees why (e.g. the database was down).

    has_reviewer: whether final_result gets a review summary — the reviewer is available ("always" or
    "on_demand"); with review off it is None.
    """

    def __init__(self, has_reviewer: bool = False) -> None:
        super().__init__()
        self.has_reviewer = has_reviewer

    @hook_config(can_jump_to=["model"])
    def after_model(self, state, runtime) -> dict[str, Any] | None:
        submission = last_submission(state.get("messages") or [])
        if submission is not None and submission.text != ANSWER_RECEIVED:
            return {"jump_to": "model"}
        return None

    @hook_config(can_jump_to=["model"])
    async def aafter_model(self, state, runtime) -> dict[str, Any] | None:
        return self.after_model(state, runtime)

    def before_agent(self, state, runtime) -> dict[str, Any] | None:
        return {"structured_response": None, "turn_execution_start": len(state.get("executed_queries") or [])}

    async def abefore_agent(self, state, runtime) -> dict[str, Any] | None:
        return self.before_agent(state, runtime)

    def after_agent(self, state, runtime) -> dict[str, Any] | None:
        executed = (state.get("executed_queries") or [])[state.get("turn_execution_start") or 0:]
        final = verify_answer(state.get("structured_response"), executed)
        record = find_execution(final.get("execution_id"), executed) if final.get("executed") else None
        final["recovered_from_text"] = any(
            (getattr(m, "additional_kwargs", None) or {}).get(RECOVERED_FLAG) for m in current_turn(state.get("messages") or [])
        )
        records = state.get("semantic_validations") or [] if self.has_reviewer else None
        final["semantic_validation"] = validation_summary(records, final.get("sql"), record)
        if final["status"] == "no_answer":
            final["model_note"] = _last_model_text(current_turn(state.get("messages") or []))
        return {"final_result": final, "structured_response": None}

    async def aafter_agent(self, state, runtime) -> dict[str, Any] | None:
        return await asyncio.to_thread(self.after_agent, state, runtime)
