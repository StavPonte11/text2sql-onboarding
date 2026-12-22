from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import Literal

# Reload trigger comment (timeout added)


class AgentSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    ESCA_API_KEY: str = ""
    ESCA_URL: str = "http://localhost:7010"
    ESCA_WRITE_ENABLED: bool = False
    LLM_API_KEY: str = "ollama"
    LLM_BASE_URL: str = "http://localhost:11434/v1"
    LLM_MODEL: str = "gemma4:e4b"
    EMBEDDER_URL: str = "http://localhost:11434/v1/embeddings"
    EMBEDDER_MODEL: str = "nomic-embed-text:latest"
    EMBEDDER_KEY: str = ""
    HYBRID_SEARCH_MAX_TABLES: int = 10
    LANGFUSE_SECRET_KEY: str = Field(min_length=1)
    LANGFUSE_PUBLIC_KEY: str = Field(min_length=1)
    LANGFUSE_BASE_URL: str = Field(min_length=1)
    CACHE_KEY_DELIMITER: str = "#@#"

    # ── Jeen Integration ──────────────────────────────────────────────────────
    JEEN_LLM_CORE_URL: str = "http://schema-modeler.dev161.internal/api/mcp"  # If empty, agent gracefully skips fetching
    JEEN_API_KEY: str = "mcp_ecd023ab04f849b36aef5d797525365c4c095052e6e07577d065bfe82507ae67"       # If empty, agent gracefully skips fetching
    SKILLS_HOT_RELOAD: bool = False  # If true, bypass Redis cache for skills
    NOMINATIM_USER_AGENT: str = "text2sql-agent/1.0"  # Nominatim acceptable-use identifier
    NOMINATIM_URL: str = "https://nominatim.openstreetmap.org/search"
    NOMINATIM_API_KEY: str | None = None
    NOMINATIM_TIMEOUT: int = Field(default=10, gt=0)  # seconds
    NOMINATIM_RATE_LIMIT_SECONDS: float = Field(default=1.0, gt=0)  # min gap between requests
    NOMINATIM_SIMPLIFY_ITERATIONS: int = Field(default=25, gt=0)  # binary-search WKT simplify steps
    LOCATION_MAX_WKT_LENGTH: int = Field(default=2100, gt=0)  # max chars for WKT polygon string

    # ── Jeen Metadata MCP Integration ─────────────────────────────────────────
    # When set, schema_explorer pulls tables/profiles from jeen-metadata via MCP
    # instead of from the local Postgres DB.  Leave empty to keep the local path.
    JEEN_METADATA_MCP_URL: str = "http://schema-modeler.dev161.internal/api/mcp"          # e.g. https://jeen-metadata.example.com/api/mcp
    JEEN_METADATA_MCP_KEY: str = "mcp_f885337e381366db5edc22093415450e38f71e997e96dc708fea69bde9529ab9"          # Bearer key from /api/mcp/keys in jeen-metadata
    JEEN_METADATA_CONNECTION_ID: int = 89     # Numeric service ID (from list_connections)
    JEEN_METADATA_SEARCH_LIMIT: int = 10     # Max tables returned by the search tool
    JEEN_METADATA_PROFILE_TIMEOUT: float = 30.0  # Per-MCP-call timeout (seconds)

    # ── Query results (both agents, see agent/utils/query_result.py) ───────────
    # SQL runs exactly as written (no LIMIT is added); the first rows are read, a bigger result is counted by Trino.
    CONTEXT_MAX_ROWS: int = Field(default=10, gt=0)  # rows of a query result an LLM sees, with the total count
    RESULT_MAX_ROWS: int = Field(default=100, gt=0)  # rows of the final result returned to the user
    DISTINCT_VALUES_MAX_ROWS: int = Field(default=50, gt=0)  # deep agent get_column_distinct_values
    ROW_COUNT_LIMIT: int = Field(default=100_000, gt=0)  # a bigger result is reported as "more than" this
    ROW_COUNT_TIMEOUT_S: float = Field(default=15.0, gt=0)  # Trino time limit for counting a big result's rows

    # ── Deep Agent ────────────────────────────────────────────────────────────
    DEEP_AGENT_SKILLS_DIR: str | None = None  # Override packaged skills dir (<dir>/<name>/SKILL.md)
    DEEP_AGENT_TRACING_ENABLED: bool = True  # Langfuse callbacks, span metadata and run scores
    DEEP_AGENT_CLARIFICATIONS_ENABLED: bool = False  # let the model ask a clarifying question instead of answering
    # serving = guardrails so today's model answers reliably (reviewer required, submit fallback);
    # training = the environment only observes: on-demand reviewer, no submit fallback, a model-call bound
    # (an RL environment — see deep_agent/run_mode.py). Not exposed on the MCP tool.
    DEEP_AGENT_MODE: Literal["serving", "training"] = "serving"
    # Independent semantic review (see deep_agent/validator/), by the `semantic-validator` subagent:
    # always = submit_answer is accepted only for SQL it passed (or that the agent disputes);
    # on_demand = the agent may call it, submit only requires that the SQL ran; off = no reviewer.
    # Unset = by mode (serving: always, training: on_demand).
    DEEP_AGENT_SEMANTIC_VALIDATION: Literal["always", "on_demand", "off"] | None = None
    DEEP_AGENT_VALIDATOR_MAX_ROUNDS: int | None = Field(default=None, gt=0)  # reviews per turn before submit stops requiring one; "none" = no limit
    DEEP_AGENT_TRAINING_MAX_MODEL_CALLS: int = Field(default=30, gt=0)  # training only: model calls per run, then no answer
    # The secret llm-core sends with a user's request (x-jeen-mcp-service-secret): proof that the x-jeen-user-id
    # header is to be believed. Used only while row security is on (agent.row_security.identity); unset = nobody can prove it.
    MCP_SERVICE_SECRET: str | None = None
    # Row-level security (agent.row_security): off unless ROW_SECURITY_ENABLED. When on, the agent will not start
    # without the settings below, and a user's queries are limited to what Mirage permits.
    ROW_SECURITY_ENABLED: bool = False
    MIRAGE_URL: str | None = None
    MIRAGE_API_KEY: str | None = None
    MIRAGE_VERSION: str = "7"
    MIRAGE_REALITY_ID: str = "REAL0"
    MIRAGE_IS_REAL: bool = True
    MIRAGE_POLICY_ID: str = "1"
    MIRAGE_CACHE_TTL_S: float = Field(default=30.0, ge=0)  # the longest a revocation can take to apply
    ROW_SECURITY_JEEN_API_URL: str | None = None  # root of Jeen Metadata's API; unset = JEEN_METADATA_MCP_URL without /api/mcp
    JEEN_METADATA_CACHE_TTL_S: float = Field(default=300.0, ge=0)  # metadata read cache (0 disables)
    JEEN_METADATA_REUSE_SESSION: bool = True                       # keep one MCP session open per event loop
    # Prompts (see deep_agent/prompts/registry.py): Langfuse is the source of truth; the packaged .md files are the
    # fallback when Langfuse is unreachable or has no such prompt. Set false to always use the packaged files.
    DEEP_AGENT_LANGFUSE_PROMPTS: bool = True       # serve text2sql/deep_agent/<name> prompts from Langfuse
    DEEP_AGENT_PROMPT_LABEL: str = "production"    # Langfuse prompt label to serve
    DEEP_AGENT_LANGFUSE_FOLDER: str = "text2sql/deep_agent"  # Langfuse prompt folder (Langfuse shows "/" as folders)
    DEEP_AGENT_PROMPT_CACHE_TTL_S: int = Field(default=60, ge=0)
    # Serving (see deep_agent/service.py)
    DEEP_AGENT_CHECKPOINT_DB_URL: str | None = None       # postgresql://... for durable deep-agent threads; unset = in-memory

    # ── Trino connection info for explicit catalog/schema qualification ──
    TRINO_CATALOG: str = ""
    TRINO_SCHEMA: str = ""

    # ── G4: Feature Flags & Execution Modes ──────────────────────────────────
    BACKEND_URL: str = "http://localhost:8000"  # Studio backend URL
    REDIS_URL: str = "redis://localhost:6379"

    # Langfuse prompt names
    LANGFUSE_PROMPT_SCHEMA_EXPLORER: str = "text2sql/schema_explorer"
    LANGFUSE_PROMPT_QUERY_BUILDER: str = "text2sql/query_builder"
    LANGFUSE_PROMPT_REJECTION_ROUTER: str = "text2sql/rejection_router"

    LANGFUSE_PROMPT_EXTRACTOR: str = "text2sql/enrichment_extractor"
    LANGFUSE_PROMPT_LOC_EXTRACTOR: str = "text2sql/loc_extractor"
    LANGFUSE_PROMPT_LOC_EXTRACTOR_INSTRUCTION: str = (
        "text2sql/location_wkt_instruction"
    )
    
    LANGFUSE_PROMPT_REFINER: str = "text2sql/refiner_step2"
    LANGFUSE_PROMPT_CATEGORY_ENRICHMENT: str = "text2sql/category_enrichment"
    LANGFUSE_PROMPT_DETECT_AMBIGUITY: str = "text2sql/detect_ambiguity"

    LANGFUSE_PROMPT_FINALIZER: str = "text2sql/finalizer"

    MAX_REFINER_ITERATIONS: int = Field(default=20, gt=0)
    REFINER_SCHEMA_CONTEXT_TABLES: int = Field(default=8, gt=0)

    # ── G2-01: Table Scoping ──────────────────────────────────────────────────
    DEFAULT_TABLE_SCOPING_MODE: Literal["strict", "hybrid"] = "hybrid"

    ENABLE_SKILL_INJECTION: bool = False

    # ── G2-04: Satisfaction Check ─────────────────────────────────────────────
    SATISFACTION_CHECK_ENABLED: bool = True
    SATISFACTION_CHECK_EXECUTION: bool = True
    SATISFACTION_CHECK_PLAUSIBILITY: bool = True
    SATISFACTION_CHECK_COLUMNS: bool = False
    SATISFACTION_CHECK_SEMANTIC: bool = False  # LLM-heavy, off by default
    SATISFACTION_MIN_ROWS: int = 1
    SATISFACTION_MAX_ROWS: int = 50_000
    SATISFACTION_SEMANTIC_THRESHOLD: float = 0.75
    SATISFACTION_MAX_FAILURES: int = 2  # escalate to HITL after this many check failures

    # ── Ambiguity Resolution ──────────────────────────────────────────────────
    ENABLE_AMBIGUITY_DETECT: bool = False
    MAX_AMBIGUITY_RETRIES: int = 2  # max times user can clarify before hard stop

    # ── G2-05: Redis Schema Cache ─────────────────────────────────────────────
    SCHEMA_CACHE_TTL: int = Field(default=600, gt=0)    # seconds — DDL content

    @field_validator("DEEP_AGENT_VALIDATOR_MAX_ROUNDS", mode="before")
    @classmethod
    def _no_limit(cls, value):
        # Env vars can't hold None; these spellings mean "no limit".
        if isinstance(value, str) and value.strip().lower() in ("", "none", "null", "unlimited"):
            return None
        return value


settings = AgentSettings()
