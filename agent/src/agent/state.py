from typing import Annotated, TypedDict, Any, Literal, Optional
from langchain_core.messages import BaseMessage
from langgraph.graph.message import add_messages
import operator


class AgentState(TypedDict):
    user_query: str
    execution_path: Annotated[list[str], operator.add]
    messages: Annotated[list[BaseMessage], add_messages]
    query_enrichments: list[dict[str, Any]]
    filter_enrichments: list[dict[str, Any]] | None
    jeen_catalog: str
    sql_query: str
    trino_error: str | None
    refinement_count: int
    raw_data_ref: str | None
    summary: str
    sql_explanation: str
    allowed_tables: list[str] | None
    allowed_statuses: list[str] | None
    feedback: str | None
    rejection_category: str | None
    feedback_route: str | None
    non_interactive: bool | None
    active_extractors: list[dict[str, str]] | None
    active_skills: list[str] | None
    loaded_skills: list[dict] | None
    connection_id: int
    last_error: str | None
    esca_write_failed: bool | None
    inline_result_rows: list[list[Any]] | None      # the latest result's first RESULT_MAX_ROWS rows
    inline_result_columns: list[str] | None
    final_result: dict[str, Any] | None            # the latest result for the user (agent.utils.query_result.result_view)
    executed_sql: str | None                       # the SQL final_result belongs to (None after a failed run)
    attempt_history: list[dict[str, Any]] | None
    schema_explorer_retry_count: int | None
    refiner_reasoning: str | None
    # G2-01: table scoping
    scoping_mode: Literal["strict", "hybrid"] | None  # controlled via config / runtime_flags
    # G2-02: HITL escalation
    escalated: bool | None
    escalation_reason: str | None
    access_denied: str | None  # the table the user has no access to, once refused twice: the run stops (row_security)
    # G2-04: satisfaction check
    satisfaction_failures: list[str] | None
    satisfaction_fail_count: int | None
    # G4: feature flags & execution modes
    execution_mode: str | None          # e.g. "cost_saving", "high_quality", "benchmark"
    runtime_flags: dict[str, Any] | None  # resolved by init_flags_node
    # ── Map related state ─────────────────────────────────────────────────────
    locations_dict: dict[str, dict[str, str]] | None
    location_wkt_instruction: str | None
    locations_analysis: str | None
    is_satisfied: bool | None
    current_result_row_count: str | None  # the latest result's total row count, as text ("6,000" / "more than 100,000")
    current_result_data: str | None       # what the refiner sees: a count note + up to CONTEXT_MAX_ROWS rows
    # ── Ambiguity Detection (detect_ambiguity node) ───────────────────────────
    # Raw parsed JSON output from the detect_ambiguity LLM call.
    ambiguity_result: Optional[dict] | None
    # Drives the conditional edge: "clear" | "ambiguous" | "unanswerable"
    ambiguity_type: Optional[Literal["clear", "ambiguous", "unanswerable"]] | None
    # Populated on "ambiguous" terminal — the clarifying question shown to the user.
    clarifying_questions: str | None
    # Populated on "unanswerable" terminal.
    failure_reason: str | None
    # Counts how many times ambiguity_resolution has been attempted (loop guard).
    ambiguity_retry_count: int | None
