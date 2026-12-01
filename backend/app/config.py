from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from python_core_utils.auth.config import SSOSettings


class AuthSettings(SSOSettings):
    # If a user belongs to this SSO group/claim they are granted admin privileges.
    # Set to empty string "" to disable group-based admin promotion.
    SSO_ADMIN_GROUP: str = "Agency"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    DATABASE_URL: str = "sqlite:///./text2sql.db"
    REDIS_URL: str = "redis://localhost:6379"
    LLM_API_KEY: str = "ollama"
    LLM_BASE_URL: str = "http://localhost:11434/v1"
    LLM_MODEL: str = "gemma4:e4b"
    LANGFUSE_PUBLIC_KEY: str = ""
    LANGFUSE_SECRET_KEY: str = ""
    LANGFUSE_HOST: str = "https://cloud.langfuse.com"
    # Read question details here when LANGFUSE_HOST can't be read or has no
    # record of them (e.g. a self-hosted LANGFUSE_HOST, runs written to Cloud).
    # Off until both keys are set.
    LANGFUSE_FALLBACK_HOST: str = "https://cloud.langfuse.com"
    LANGFUSE_FALLBACK_PUBLIC_KEY: str = ""
    LANGFUSE_FALLBACK_SECRET_KEY: str = ""
    CORS_ORIGINS: list[str] = [
        "http://localhost:5173",
        "http://localhost:3000",
        "http://localhost:8080",
        "http://host.docker.internal:5173",
    ]

    # Agent MCP service URL (internal service-to-service)
    AGENT_URL: str = "http://localhost:8001"
    AGENT_READ_TIMEOUT_SECONDS: float = 900.0
    # The model the agent runs on (its LLM_MODEL). Shown as the default in the
    # evaluation model picker when the agent can't list its models itself.
    AGENT_LLM_MODEL: str = ""
    AGENT_SUGGEST_FIXES_TIMEOUT_SECONDS: float = 300.0
    # How long to wait for Jeen's metadata MCP (listing a big connection's
    # tables can take minutes); the frontend's nginx waits up to 300s
    JEEN_MCP_READ_TIMEOUT_SECONDS: float = 300.0
    EVALUATION_SERVICE_URL: str = "http://localhost:8001"
    # Overall deadline for one evaluation run (the service runs it as a
    # background job that the backend polls)
    EVALUATION_TIMEOUT_SECONDS: float = 6 * 3600.0
    EVALUATION_POLL_INTERVAL_SECONDS: float = 10.0
    # Consecutive failed polls tolerated (e.g. while the service restarts)
    EVALUATION_POLL_MAX_ERRORS: int = 30

    # Jeen MCP
    JEEN_METADATA_MCP_URL: str = "http://schema-modeler.dev161.internal/api/mcp"
    JEEN_METADATA_MCP_KEY: str = (
        "mcp_d61337a926f6b1e1c88218994c731c28d64ff925918a2dd384c89db1383ee7e3"
    )
    JEEN_METADATA_CONNECTION_ID: int = 89
    # Jeen's prompt-lab endpoint (the Prompt tab's tests): only keys with
    # "Prompt lab" turned on in Jeen may use it. Empty: JEEN_METADATA_MCP_URL
    # + "/prompt-lab".
    JEEN_PROMPT_LAB_MCP_URL: str = ""

    # Bearer key for the read-only /api/export endpoints (scripts outside the
    # app, which can't sign in with SSO). Empty: those endpoints are off.
    EVAL_EXPORT_API_KEY: str = ""

    APP_ENV: str = "development"
    RUN_SEED: bool = False
    RUN_INFRA_INIT: bool = False
    # Trino connection
    TRINO_HOST: str = "localhost"
    TRINO_PORT: int = 8080
    TRINO_USER: str = "trino"
    TRINO_PASSWORD: str = ""
    TRINO_CATALOG: str = "tpch"
    TRINO_SCHEMA: str = "tiny"
    TRINO_HTTP_SCHEME: str = "http"
    TRINO_REQUEST_TIMEOUT: float = 30.0
    TRINO_ENABLED: bool = True  # Set False to disable real Trino calls
    TRINO_VERIFY: bool | str = (
        False  # True to verify standard SSL, False to ignore, or path to cabundle.crt
    )
    TRINO_CERT_PATH: str | None = (
        None  # Path to client certificate for mTLS (.crt / .pem)
    )
    TRINO_KEY_PATH: str | None = (
        None  # Path to client private key for mTLS (.key / .pem)
    )

    # Starburst Galaxy Configuration
    USE_GALAXY: bool = False
    GALAXY_HOST: str = ""
    GALAXY_PORT: int = 443
    GALAXY_USERNAME: str = ""
    GALAXY_PASSWORD: str = ""
    GALAXY_HTTP_SCHEME: str = "https"

    @model_validator(mode="after")
    def override_trino_settings(self) -> "Settings":
        if self.USE_GALAXY:
            if self.GALAXY_HOST:
                self.TRINO_HOST = self.GALAXY_HOST
            if self.GALAXY_PORT:
                self.TRINO_PORT = self.GALAXY_PORT
            if self.GALAXY_USERNAME:
                self.TRINO_USER = self.GALAXY_USERNAME
            if self.GALAXY_PASSWORD:
                self.TRINO_PASSWORD = self.GALAXY_PASSWORD
            if self.GALAXY_HTTP_SCHEME:
                self.TRINO_HTTP_SCHEME = self.GALAXY_HTTP_SCHEME
            self.TRINO_VERIFY = True
        return self

    # Langfuse run-item finalization wait (used by wait_for_run_items to gate cleanup)
    # Increase LANGFUSE_WAIT_MAX_ATTEMPTS on slow private-network deployments.
    LANGFUSE_WAIT_MAX_ATTEMPTS: int = 20
    LANGFUSE_WAIT_INITIAL_DELAY_SECS: float = 0.5
    LANGFUSE_WAIT_BACKOFF_FACTOR: float = 1.5
    # Concurrency and Trino
    PROFILER_MAX_CONCURRENT_QUERIES: int = 10
    PROFILING_CHUNK_SIZE: int = 5
    TEMPORAL_HOST: str = "localhost:7233"

    # JWT Config
    JWT_SECRET: str = "dev-secret-change-in-production"
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_HOURS: int = 8

    # Embedder Config
    EMBEDDER_URL: str = "http://host.docker.internal:11434/v1/embeddings"
    EMBEDDER_MODEL: str = "nomic-embed-text:latest"
    EMBEDDER_KEY: str = ""

    FLAG_CACHE_TTL: int = 30
    MODE_CACHE_TTL: int = 30

    EVAL_THRESHOLD: float = 0.5


settings = Settings()
auth_settings = AuthSettings()
