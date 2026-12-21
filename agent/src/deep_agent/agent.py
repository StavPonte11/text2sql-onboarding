"""
Agent logic and LangGraph harness for the Deep Agent.

The system prompt is served by deep_agent.prompts.registry (Langfuse `text2sql/deep_agent/system` when
DEEP_AGENT_LANGFUSE_PROMPTS is on, else the packaged prompts/system.md). The connection's catalog
is added to every model call by CatalogMiddleware (deep_agent.middleware.catalog).
"""


from deepagents import create_deep_agent as create_harness_agent
from deepagents.middleware.subagents import DEFAULT_GENERAL_PURPOSE_DESCRIPTION, DEFAULT_SUBAGENT_PROMPT
from langchain.agents.middleware import ModelCallLimitMiddleware
from langchain_core.language_models import BaseChatModel
from langgraph.checkpoint.memory import MemorySaver

from agent.config import settings
from agent.llm import get_llm
from deep_agent.answer.middleware import AnswerVerificationMiddleware, SubmitApprovalMiddleware, submit_fallback
from deep_agent.answer.schema import TOOL_NAME, answer_schema, submission_strategy
from deep_agent.context import DeepAgentContext, DeepAgentContextMiddleware
from deep_agent.middleware.catalog import CatalogMiddleware
from deep_agent.middleware.refusal_stop import RefusalStopMiddleware
from deep_agent.middleware.repeat_guard import RepeatedCallGuardMiddleware
from deep_agent.middleware.tool_filter import BuiltinToolFilterMiddleware
from deep_agent.prompts.registry import PromptLinkMiddleware, load_prompt, local_prompt
from deep_agent.resources import build_resources
from deep_agent.tools import DEEP_AGENT_TOOLS
from deep_agent.run_mode import AgentMode, validation_for
from deep_agent.validator.modes import ReviewTurnMiddleware, review_instructions, validator_subagent
from deep_agent.validator.reviewer import ValidationMode

# Packaged system prompt (the Langfuse-managed version, when enabled, is loaded per agent build; the service rebuilds when it changes).
SYSTEM_PROMPT = local_prompt("system")

# Appended to the system prompt only when DEEP_AGENT_CLARIFICATIONS_ENABLED is on.
CLARIFICATION_PROMPT = """
If the question is genuinely ambiguous, set `needs_clarification` (a short Hebrew question to the user) instead of `sql`.
"""


def _general_purpose_subagent(extra_middleware: list | None = None) -> dict:
    """deepagents' default `task` subagent, with our request context and the catalog it can no longer fetch itself."""
    return {
        "name": "general-purpose",
        "description": DEFAULT_GENERAL_PURPOSE_DESCRIPTION,
        "system_prompt": DEFAULT_SUBAGENT_PROMPT,
        "middleware": [DeepAgentContextMiddleware(), CatalogMiddleware(), BuiltinToolFilterMiddleware(),
                       RefusalStopMiddleware(), *(extra_middleware or [])],
    }


def create_deep_agent(
    model: BaseChatModel | None = None,
    clarifications_enabled: bool | None = None,
    checkpointer=None,
    semantic_validation: ValidationMode | None = None,
    validator_model: BaseChatModel | None = None,
    mode: AgentMode | None = None,
    max_model_calls: int | None = None,
):
    """
    Creates and returns a compiled LangGraph deep agent.

    Invoke with a per-request context, e.g.
        agent.ainvoke(inputs, config, context=DeepAgentContext(connection_id=89, user_id="u1"))

    Args:
        model: Chat model override (tests); defaults to the configured LLM.
        clarifications_enabled: Override DEEP_AGENT_CLARIFICATIONS_ENABLED (tests).
        checkpointer: Thread persistence (e.g. AsyncPostgresSaver); defaults to an in-memory saver.
        semantic_validation: Override DEEP_AGENT_SEMANTIC_VALIDATION: always | on_demand | off; default by mode.
        validator_model: Model for the independent reviewer; defaults to the agent's model. In training mode use a
            fixed model, not the policy being trained (it would learn to fool its own reviewer).
        mode: serving | training (deep_agent.run_mode); defaults to DEEP_AGENT_MODE.
        max_model_calls: Training only — model calls per run before it ends with no answer; defaults to
            DEEP_AGENT_TRAINING_MAX_MODEL_CALLS.
    """
    if clarifications_enabled is None:
        clarifications_enabled = settings.DEEP_AGENT_CLARIFICATIONS_ENABLED
    run_mode = mode or settings.DEEP_AGENT_MODE
    is_training = run_mode == "training"
    validation = validation_for(run_mode, semantic_validation or settings.DEEP_AGENT_SEMANTIC_VALIDATION)
    llm = model or get_llm()
    memory = checkpointer or MemorySaver()
    resources = build_resources()
    review_required = validation == "always"            # submit needs a validator pass
    has_reviewer = validation in ("always", "on_demand")  # the semantic-validator subagent is available
    # serving (review required): submit_answer runs the review; on_demand: the agent asks for it (review_instructions)
    validator_description, review_prompt = review_instructions(review_required) if has_reviewer else ("", "")
    served = load_prompt("system")
    system_prompt = served.text + (CLARIFICATION_PROMPT if clarifications_enabled else "") + review_prompt
    # Training bounds every agent's model calls per run — the main agent's and each subagent run's (a delegated
    # task must not escape the budget). Serving has no bound.
    limit = max_model_calls or settings.DEEP_AGENT_TRAINING_MAX_MODEL_CALLS

    def call_limit() -> list:
        return [ModelCallLimitMiddleware(run_limit=limit, exit_behavior="end")] if is_training else []

    subagents = [_general_purpose_subagent(call_limit())]
    reviewer = None
    if has_reviewer:
        validator = validator_subagent(validator_model or llm, call_limit(), validator_description)
        subagents.append(validator)
        reviewer = validator["runnable"] if review_required else None  # serving: submit_answer runs the review

    agent = create_harness_agent(
        model=llm,
        tools=DEEP_AGENT_TOOLS,
        system_prompt=system_prompt,
        subagents=subagents,
        middleware=[
            DeepAgentContextMiddleware(),
            CatalogMiddleware(),
            PromptLinkMiddleware(served),
            *submit_fallback(TOOL_NAME, strict=is_training),
            *call_limit(),
            AnswerVerificationMiddleware(has_reviewer),
            *([ReviewTurnMiddleware()] if has_reviewer else []),
            SubmitApprovalMiddleware(review_required, settings.DEEP_AGENT_VALIDATOR_MAX_ROUNDS, reviewer),
            BuiltinToolFilterMiddleware(),
            RepeatedCallGuardMiddleware(),
            RefusalStopMiddleware(),
        ],
        response_format=submission_strategy(answer_schema(clarifications_enabled, has_reviewer)),
        context_schema=DeepAgentContext,
        checkpointer=memory,
        backend=resources.backend,
        skills=resources.skills,
        permissions=resources.permissions,
    )

    return agent
