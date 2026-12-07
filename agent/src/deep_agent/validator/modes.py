"""
How the reviewer (deep_agent.validator.reviewer) is wired into the agent — DEEP_AGENT_SEMANTIC_VALIDATION:

- always     the `semantic-validator` subagent is available through `task`, and submit_answer is accepted
             only for SQL it passed (or that the agent disputes) — see SubmitApprovalMiddleware
             (deep_agent.answer.middleware).
- on_demand  the subagent is available and the agent decides whether to call it; submit_answer only requires
             that the SQL ran (the training-mode default, deep_agent.run_mode).
- off        no reviewer; submit_answer still requires that the SQL ran.

The model is told what its mode does (review_instructions): with always, submit_answer reviews SQL the reviewer
hasn't seen, so calling it is optional (REVIEW_PROMPT); with on_demand nothing reviews a submission, so it is told to
ask for the review before submitting (ON_DEMAND_REVIEW_PROMPT, the wording before review-on-submit). Apart from this
section, serving and training show the model the same prompt and tools.

ReviewTurnMiddleware starts every turn with no review records and copies the user's messages into
state for the reviewer (subagents don't receive the conversation).
"""

from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.language_models import BaseChatModel

from deep_agent.context import DeepAgentRuntimeState, is_user_message
from deep_agent.validator.reviewer import VALIDATOR_NAME, build_validator

# What the main agent sees about the subagent (in the `task` tool's list of subagents).
_HOW_TO_SEND = (
    "It reads a SQL query against the user's request and the catalog (it doesn't run queries) and returns JSON "
    "{verdict: pass|fail|needs_check, issues: [{problem, evidence}], checks: [...]}. Send exactly two things in the description: "
    "the SQL in a ```sql block, and your interpretation choices as a list of lines starting with '- '. Nothing else "
    "is read: the reviewer gets the user's messages and this SQL's result rows itself."
)
# always (serving): submit_answer reviews SQL the reviewer hasn't seen (SubmitApprovalMiddleware); calling it is optional
VALIDATOR_DESCRIPTION = ("Independent reviewer. submit_answer has your SQL reviewed by it, so calling it yourself "
                         "is optional (e.g. for a draft). " + _HOW_TO_SEND)
# on_demand (training default): nothing reviews a submission, the agent decides whether to call the reviewer
ON_DEMAND_VALIDATOR_DESCRIPTION = "Independent reviewer — call it before submit_answer. " + _HOW_TO_SEND

# Appended to the main system prompt when review is required: submit_answer has the SQL reviewed.
REVIEW_PROMPT = """
## Submitting (reviewed)

1. The final SQL must have run successfully with `execute_trino_query` in this turn — check its rows.
2. Call `submit_answer` with exactly that SQL and your assumptions. The `semantic-validator` reviews SQL it hasn't seen before the answer is accepted — you don't need to call it yourself.
3. Pass → your answer is delivered. Fail → you get its issues: fix the SQL, run it, and submit again; if you are sure the reviewer is wrong, submit the same SQL with `validation_response` explaining why. Needs check → run exactly the checks it names with `execute_trino_query`, then submit again (the review sees their results).

`submit_answer` is refused for SQL that hasn't run successfully in this turn.
"""

# Appended instead when the reviewer is optional (on_demand): the agent asks for the review itself.
ON_DEMAND_REVIEW_PROMPT = """
## Before you submit (required)

1. The final SQL must have run successfully with `execute_trino_query` in this turn — check its rows.
2. Ask the `semantic-validator` to review it: `task` with subagent_type `semantic-validator`, the SQL in a ```sql block and your assumptions as `- ` lines.
3. Pass → call `submit_answer` with exactly that SQL (after any change, have it reviewed again before submitting). Fail → fix the SQL and repeat 1–2; if you are sure the reviewer is wrong, you may submit the same SQL with `validation_response` explaining why. Needs check → run exactly the checks it names with `execute_trino_query`, then ask for review again (it sees their results).

`submit_answer` is refused for SQL that hasn't run successfully in this turn.
"""


def review_instructions(review_required: bool) -> tuple[str, str]:
    """The reviewer's description and the prompt section for this mode: review on submit, or the agent's call."""
    if review_required:
        return VALIDATOR_DESCRIPTION, REVIEW_PROMPT
    return ON_DEMAND_VALIDATOR_DESCRIPTION, ON_DEMAND_REVIEW_PROMPT

class ReviewTurnMiddleware(AgentMiddleware):
    """Start every turn with no review records, and give the reviewer the user's messages."""

    state_schema = DeepAgentRuntimeState

    def before_agent(self, state, runtime) -> dict[str, Any] | None:
        user_messages = [m.text for m in state.get("messages") or [] if is_user_message(m) and m.text.strip()]
        return {"semantic_validations": None, "user_messages": user_messages}  # None resets (context.merge_reviews)

    async def abefore_agent(self, state, runtime) -> dict[str, Any] | None:
        return self.before_agent(state, runtime)


def validator_subagent(model: BaseChatModel, extra_middleware: list | None = None,
                       description: str = VALIDATOR_DESCRIPTION) -> dict[str, Any]:
    """The reviewer as a deepagents CompiledSubAgent (called through `task`, and by submit_answer in serving)."""
    return {"name": VALIDATOR_NAME, "description": description, "runnable": build_validator(model, extra_middleware)}
