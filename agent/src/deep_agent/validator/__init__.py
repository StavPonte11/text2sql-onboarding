"""
Independent semantic review of the Deep Agent's SQL — before it is submitted.

The order is: run the SQL (execute_trino_query) → submit the run by its execution_id (submit_answer). In
serving (`always`) the semantic-validator reviews that run's SQL on submit, unless it already reviewed it; the
agent may also call it earlier through `task`. The reviewer is a separate agent with a fresh context and no SQL
tools — it judges by reading; its input is built by our code from facts — the user's own messages, the SQL, its
recorded rows, the agent's assumptions (as claims to check), the catalog and the date — never from the agent's
reasoning. It returns pass, fail with issues and evidence, or needs_check with checks to run; on fail the agent
goes back to work, or disputes (submits the same run with `validation_response`, shown to the user).

DEEP_AGENT_SEMANTIC_VALIDATION: `always` (serving default) accepts a submission only once its run's SQL passed
review (or is disputed); `on_demand` (training default) offers the reviewer through `task` and lets the agent decide;
`off` drops it. Acceptance is decided in deep_agent.answer.middleware.SubmitApprovalMiddleware.

- reviewer.py  the reviewer agent: verdicts (pass / fail / needs_check), its facts-only input, verdict records
- modes.py     the wiring: the subagent, the review instructions per mode, the per-turn reset
"""
