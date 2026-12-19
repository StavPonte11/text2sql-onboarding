# Text2SQL Agent Service

This service runs the LangGraph-based multi-agent pipeline for translating natural language to SQL.

## Architecture

Below is the execution graph of the agent:

```mermaid
graph TD
    START((START)) --> validate_config
    validate_config --> schema_explorer
    
    schema_explorer --> route_after_explorer
    
    route_after_explorer -- hallucination --> sql_static_validations
    sql_static_validations --> check_hallucination_retry
    check_hallucination_retry -- retry --> schema_explorer
    check_hallucination_retry -- escalate --> hitl_escalation
    
    route_after_explorer -- ambiguity --> hitl_escalation
    route_after_explorer -- tools --> process_tool_call
    process_tool_call --> schema_explorer
    route_after_explorer -- success --> query_builder
    
    hitl_escalation --> schema_explorer
    
    query_builder --> refiner
    refiner --> satisfaction_check
    
    satisfaction_check -- success --> finalizer
    satisfaction_check -- fail/retry --> refiner
    satisfaction_check -- fail/escalate --> hitl_escalation
    
    finalizer --> END((END))
```


## Identifying the agent's queries in Trino

Every query the agent process sends to Trino is recorded with `source = "jarvis"` (both agents, including
row counts, validation and data exploration). The SQL text is not changed.

```sql
SELECT query_id, state, created, query FROM system.runtime.queries WHERE source = 'jarvis'
```

The name is declared in `agent/__init__.py` (`core.query_source`). The backend and the worker don't declare
one, so their queries keep the Trino client's default. Trino's resource groups and access-control rules can
match on `source`: check yours if any select the default `trino-python-client`.

## Running the deep agent locally

Code layout (`src/deep_agent/`):

```
agent.py          create_deep_agent(): wires model, tools, prompt, skills, middleware, subagents
service.py        run_deep_chat(): serving behind chat_with_agent (threads, timeout_s, streaming, response)
cli.py            developer CLI
context.py        per-request context, state fields, user-message helpers, date prefix
observability.py  Langfuse run config and scores
resources.py      skills wiring (read-only /skills/)
tools/            what the model can call: sql, metadata, location (+ envelope, trino_errors)
answer/           the final answer: schema, verification (did the SQL run), middleware, render
validator/        independent semantic review before submit: reviewer (the agent), modes (wiring)
middleware/       cross-cutting: catalog in every model call, built-in tool filter
prompts/          system.md, validator.md + registry.py (Langfuse / packaged)
skills/           temporal-analyst, spatial-analyst
```

The deep agent (`src/deep_agent/`) has a CLI entry point:

```bash
uv sync
uv run deep-agent "כמה טיסות המריאו מצרפת"           # single question, fresh thread
uv run deep-agent --interactive --session-memory      # REPL, shared thread across questions
uv run deep-agent "..." --connection-id 89            # override JEEN_METADATA_CONNECTION_ID
uv run deep-agent "..." --log-file runs/runs.jsonl    # append one JSON line per run
```

It reads the same `agent/.env` settings as the API (LLM, Trino, Jeen metadata MCP, Langfuse).
Run logs are opt-in and git-ignored (`agent/runs/`, `agent/*.jsonl`, `agent/*.csv`); Langfuse is the system of record for traces.

### Semantic validation (deep agent)

A SQL answer needs two approvals **before** it is submitted:

1. **It ran:** the SQL executed successfully with `execute_trino_query` in this turn (the user gets that execution's
   result: up to `RESULT_MAX_ROWS` rows and its total row count). A SQL that differs from the executed one only in its
   outer `LIMIT` counts when the recorded result proves both return the same rows (that run's `LIMIT` cut nothing and
   the new one keeps every row); otherwise it is refused and must be run as written. Reviews follow the same rule.
2. **It answers the question:** the `semantic-validator` subagent (`src/deep_agent/validator/`) passed it. The agent
   calls it through `task` with the SQL and its assumptions; the reviewer's input is built by our code from facts — the
   user's own messages, the SQL, its recorded rows, the assumptions as claims to check, the catalog and the date —
   never from the agent's reasoning. It judges by reading (no SQL tools) and returns pass, fail with issues and
   evidence, or — rarely, when only data can settle a doubt it can see — needs_check with specific checks; the agent
   runs them and asks for review again, and the reviewer then sees their real results (prompt: `prompts/validator.md`,
   `text2sql/deep_agent/validator` in Langfuse).

`submit_answer` only checks those records. Without them it is refused with the reason and the agent continues; a SQL
changed after its review needs a new one. After a fail the agent fixes the SQL, or disputes: it submits the same SQL
with `validation_response` (recorded as disputed and shown to the user).

| Setting | Default | |
|---|---|---|
| `DEEP_AGENT_MODE` | `serving` | `training` = an RL environment (below). Also `create_deep_agent(mode=...)`; not exposed on the MCP tool |
| `DEEP_AGENT_SEMANTIC_VALIDATION` | by mode | `always` (serving default); `on_demand` (training default) = the reviewer is offered and the agent decides whether to call it; `off` = no reviewer. In the last two only approval 1 is required. An explicit value wins in either mode |
| `DEEP_AGENT_VALIDATOR_MAX_ROUNDS` | none | optional: after this many reviews in a turn, an unreviewed SQL is accepted as `not_validated` |
| `DEEP_AGENT_TRAINING_MAX_MODEL_CALLS` | `30` | training only: model calls per run, then it ends with no answer (`create_deep_agent(max_model_calls=...)`) |

**Run modes** (`deep_agent/run_mode.py`). *Serving* adds guardrails so today's model answers reliably: the reviewer is
required, an answer written as text is recovered, and a model that stops without submitting is reminded. *Training*
only observes: the reviewer is on demand, no recovery or reminder (no `submit_answer` = no answer), a model-call bound,
and traces tagged `training`. The prompt, tools, `submit_answer` schema and the "this SQL must have run" check are the
same in both, so a policy trained in one carries over to the other. In training, give the reviewer a fixed
`validator_model`, not the policy being trained.

The response's `semantic_validation` reports the review of the **final** SQL: `verdict` (`passed` / `disputed` /
`not_validated`), `rounds`, `issues`, `reviewed_final_sql`. Langfuse gets `validation_rounds` and, when the final SQL
was reviewed, `semantic_validation_passed`.

### SQL safety (deep agent)

Every SQL the deep agent runs goes through `agent/utils/sql_guard.py` (sqlglot, Trino dialect):
- exactly one read-only statement (`SELECT` / `WITH` / set operations, plus `SHOW` / `DESCRIBE`); writes, DDL, `CALL`, `SET`, multi-statements, SQL comments and `TABLE(...)` pass-through functions are rejected with `FORBIDDEN_STATEMENT`
- the SQL is never rewritten: no `LIMIT` is added (row limits are applied when the rows are read, below)
- table and column names in `get_sample_rows` / `get_column_distinct_values` are parsed and quoted by sqlglot, never string-interpolated

The guard is an application-level control. The Trino principal used by the agent should also be SELECT-only.

### Query results and row limits (both agents)

SQL runs exactly as written (`agent/utils/query_result.py`). Only the first rows are read: one more than needed,
then the query is cancelled. When more rows exist, Trino counts them without sending them (`SELECT count(*)` over the
query, capped and time-limited), so an LLM always learns the real size of a result ("6,000 rows in total; showing
the first 10"):

| Setting | Default | |
|---|---|---|
| `CONTEXT_MAX_ROWS` | `10` | rows of a query result any LLM sees: deep agent tool results and reviewer, structured refiner and finalizer |
| `RESULT_MAX_ROWS` | `100` | rows of the final result returned to the user (`result` in the response, and the table in `summary`) |
| `DISTINCT_VALUES_MAX_ROWS` | `50` | values shown by the deep agent's `get_column_distinct_values` |
| `ROW_COUNT_LIMIT` | `100000` | a bigger result is reported as "more than 100,000" (`total_rows_exact: false`) |
| `ROW_COUNT_TIMEOUT_S` | `15` | Trino's time limit for that count (`query_max_run_time`); a count that fails or times out is reported as "more than" the rows read |

`get_sample_rows` reads `CONTEXT_MAX_ROWS` rows of a table and doesn't count the table.

A run that raises (e.g. the model server answers 500) returns `error` with the reason and `is_unanswerable: false`
(both agents), so callers can tell a failure from an unanswerable question; the backend shows it as the request's error.

### Tracing (deep agent)

Every deep-agent run is **one Langfuse trace** built by `deep_agent.observability.build_run_config()`:
- session = thread id, user = `user_id`, tag `deep-agent`, metadata `agent_version` (`DEEP_AGENT_VERSION` env, e.g. the git SHA, else the package version) and `connection_id`
- all model calls, tool calls, and subagent calls are nested observations
- `execute_trino_query` / `get_sample_rows` / `get_column_distinct_values` observations carry `trino_query_id`, `execution_time_ms`, `total_rows`, `total_rows_exact` (or Trino's `error_name` / `error_type`) as metadata
- run-level scores: `deep-agent.model_calls`, `.tool_calls`, `.sql_executions`, `.latency_s`

In Langfuse, filter traces by **tag = `deep-agent`** (save it as a view). Disable tracing with `DEEP_AGENT_TRACING_ENABLED=false`.

**Prompts** are served from Langfuse — `text2sql/deep_agent/system` and `text2sql/deep_agent/validator`, by label
`DEEP_AGENT_PROMPT_LABEL` (default `production`) — and each trace links to the prompt version it used. A label move
takes effect from the next request, no redeploy. The packaged `prompts/*.md` are the fallback when Langfuse is
unreachable or has no such prompt; `DEEP_AGENT_LANGFUSE_PROMPTS=false` always uses them. After editing the `.md` files,
push them as a new version: `uv run python scripts/sync_deep_agent_prompts.py --label staging`.

### Serving the deep agent

The agent service exposes one MCP tool per agent, each with only its own arguments, and the backend one endpoint per tool:

| Backend endpoint | MCP tool |
|---|---|
| `POST /api/agent/chat` | `chat_with_agent` (the legacy graph) |
| `POST /api/agent/deep/chat` | `deep_agent` |

| Setting / argument | Effect |
|---|---|
| `thread_id` | continue a thread on the same agent; resuming a thread the deep agent never saw returns an error |
| `DEEP_AGENT_CHECKPOINT_DB_URL=postgresql://…` | durable deep-agent threads (shared by replicas, survive restarts); unset = in-memory |
| `timeout_s` argument | how long the caller waits; the run is cancelled then (a query already running finishes first). Omitted = no limit. The backend sends 290 (it waits 300). |

The deep agent is built once per process and streams the same Redis `agent_stream:{thread_id}` events as the legacy graph
(nodes `deep:<tool>` and `deep:answer`). Responses keep the legacy contract and add `verification`
(matched / not_executed / no_answer), `executed` (the final SQL ran and the rows are
Trino's), `recovered_from_text`, `semantic_validation`, `confidence` and `result`. Each turn's answer is checked only against SQL executed in that turn.

Clarifications are off (`DEEP_AGENT_CLARIFICATIONS_ENABLED=false`). When on, a clarification comes back as
`status: "interrupted"` with `interrupt_details.type = "hitl_escalation"` (`subtype: "clarification"`); the user's answer
is sent as `resume_value` (string or `{"feedback": ...}`).
