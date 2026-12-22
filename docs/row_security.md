# Row-level security for the Text2SQL agents (prototype for team review)

Status: **prototype, off by default, not wired into any service.** The Mirage filter format is assumed.

## Goal and constraints
- No supported query path returns rows the acting user may not read. Anything uncertain is refused.
- Mirage decides who may see what. This code only applies the decision.
- No Trino cluster configuration and no OPA, so enforcement is in our code, at execution.

## Approaches considered
| Approach | Verdict |
|---|---|
| Trino row filters / OPA | Strongest (also covers other clients). Not available to us. |
| Tell the model to add the filter | Not a control. Rejected. |
| Check that the generated SQL contains the filter | Fails on OR, joins, CTEs, subqueries. Rejected. |
| Append to the outer WHERE | Same failures. Rejected. |
| Views per user or group in Trino | Needs DDL rights and lifecycle; users can still name base tables. Rejected. |
| **Replace every table read with a filtered subquery, in one mandatory wrapper** | Chosen. |

## How it works
    agent code -> core.trino connection -> GuardedCursor.execute(sql)
      1. acting user          (none: refuse)
      2. Mirage policy        (no usable answer: refuse)
      3. rewrite              (anything not understood: refuse)
      4. EXPLAIN (TYPE IO)    Trino's own list of tables read must be within what step 3 checked
      5. information_schema   each of those must be a plain table, not a view
      6. run; errors that can quote row values have their message withheld

`core/connection_guard.py` is the only hook: every connection from `core.trino` passes through it, so both
agents, the Deep agent's tools and backend code using `core.trino` are covered once a service enables it.

Rewrite rules (`agent/row_security/rewriter.py`), deny by default:
- One SELECT / WITH query (or `EXPLAIN (TYPE VALIDATE)` of one, or DESCRIBE of a permitted table).
- Tables written `catalog.schema.table`. One-part names must be CTEs, which are renamed to reserved names.
- A table without a rule can't be read, including `system.*` and `information_schema`.
- Restricted table -> `(SELECT * FROM t AS __rls_t WHERE <filter>) AS alias`. Filter columns are qualified,
  values are literals built as syntax-tree nodes.
- SQL sent to Trino is printed from the analysed tree, without comments, and must parse back identically.
- Refused: table functions, recursive CTEs, sampling, time travel, bracketed joins, `fail()`, qualified
  (catalog) functions, query parameters.

## What the filter means for a question
The filter is applied to each table before anything else, so every query answers "over the rows you may read".
- **Aggregates** (counts, averages, shares, window functions, ROLLUP) cover permitted rows only. A share is a
  share of what you see, not of the whole.
- **Joins** filter each table on its own side first. A LEFT JOIN keeps the other side's row with NULL where the
  match is hidden; NOT EXISTS / NOT IN mean "none that you may see".
- **Rules don't travel along relationships.** A child table with no rule shows rows about hidden parents. Each
  such table needs its own rule; nothing detects this today.
- **Pre-aggregated or copied tables** hold whatever went into them. A row filter can't undo a total.
- **Answers say they are partial, by code.** `row_security.notice()` (Hebrew, then English) is appended to the
  answer of both agents (structured `finalizer_node`, deep `run_deep_chat`) whenever a filter was applied or a
  table was refused during the request. It names the tables, gives no row counts, and does not depend on what the
  model wrote. Reason: in end-to-end runs the model wrote things like "this is the total number of incidents in the
  country" for a user who sees a quarter of them. Views and tables the user has no rule for are no longer in
  their catalog (below), so the model no longer tries them and the notice no longer lists tables it only tried.
- **A refusal for good stops the structured agent.** The same table refused twice (or "permissions could not be
  checked" twice) ends the run with a plain message instead of retrying (`access_denied` in the graph). A different
  table refused is still recoverable (view, then base table). The deep agent has the same stop, as a middleware
  (`deep_agent/middleware/refusal_stop.py`, main agent and subagents): before the next model call it looks at this
  turn's tool results and ends the run when one refusal appears twice. Both agents also end with the same plain
  message when the catalog can't be loaded because permissions can't be checked.
- **The model is shown only the user's tables** (`row_security/catalog.py`, applied in
  `JeenMetadataClient.get_catalog_prompt`, so both agents get it): tables with no rule for the user are removed
  with their columns; relationship lines that name any other table are removed; and the lists of values
  (`— values (all): ...`) of a table that has a row filter are removed, because they hold the values of rows the
  user may not see. It fails closed: while row security is on, no verified user, no policy, or a catalog format it
  cannot read raises instead of returning the whole catalog. This is defence in depth and fewer wasted queries;
  the guard at execution is still the boundary.
- **A hidden table must not read as a missing one.** In a real run, after tables were removed from the catalog,
  the model answered `SELECT 0` / `SELECT NULL` ("there are no incidents") for users who simply had no access: the
  same wrong message as before, now with no query refused to give the notice something to say. A note added to the
  catalog asked the model to say "no access"; `gpt-oss-120b` ignored it. So code does it: when the catalog was cut
  and a query reads no table, the notice says the answer is not from data and the user may lack access
  (`Notes.read_no_table`). Option for the team: keep hidden tables in the catalog as "no access" stubs; the model
  would then refuse by itself, at the price of telling every user which table names exist.

## Research behind the choices
- A filter in a subquery is not a security barrier by itself: an optimiser may evaluate the caller's predicate
  first and leak through errors. PostgreSQL documents this for views
  (https://www.postgresql.org/docs/current/rules-privileges.html). Trino offers no `security_barrier` or
  `MATERIALIZED` fence that we rely on, so we (a) tested error probes against Trino 443, with plain, LIMIT,
  window and CASE fences; none leaked, and (b) withhold runtime error messages regardless.
- Parser-based guards fail when they check less than the database executes (e.g. a blocklist bypass in
  Langroid's SQL agent, CVE-2026-54760). Hence allow-only rules and the second check by Trino itself.
- Common failure of application-side row security is failing open when the rewrite raises. Every error path
  here refuses.
- sqlglot's scope helpers don't report every table position, so the rewriter walks all table nodes and
  applies Trino's CTE visibility rules itself.

## Mirage integration (`agent/row_security/mirage.py`)
Follows the WireMock mapping in python-core-utils (`GET /users/{user}/permissions`, `X-Mirage-*`, `X-Reality-Id`).
Tested against that mock. **The mock's `digitalFilters` is always empty; our two filter types are a proposal.**
Unknown content denies the table. Answers are cached 30 s, so revocation takes up to 30 s; failures are not
cached and stale answers are not reused. When the real documentation arrives, expect to change `_filters()`
and `_fetch()`; `policy.py` and the rewriter should not need to.

What the mock shows and does not (`tests/row_security/test_mirage_mock_contract.py` runs our requests through the
mock's own matchers, from a copy of its mapping in `tests/row_security/fixtures/`): the request we send is one it
accepts; it knows one user (`test@example.com`, so any other user gets no policy); its only entities are
`Batteries` and `DavidBatteries`, nothing geographic; "permitted with no filters" is denied unless the table's
binding says `allow_unfiltered`. Open questions for Mirage: where geographic restrictions live, what a
`digitalFilters` item looks like (and what `withFiltersNames=true` adds), what `policyId` 1-4, `embed`
(`dynamicTags`, `shosim`) and `ttl` mean, the user key (email or id).

### Turning it on (`agent/row_security/startup.py`, called from `agent.main`)
Off unless `ROW_SECURITY_ENABLED=true`. When on, start-up fails unless `MIRAGE_URL`, `MIRAGE_API_KEY`,
`MCP_SERVICE_SECRET`, `JEEN_METADATA_MCP_KEY`, `JEEN_METADATA_CONNECTION_ID` and the Jeen API root are set (the
root is `ROW_SECURITY_JEEN_API_URL`, or `JEEN_METADATA_MCP_URL` without `/api/mcp`). Optional: `MIRAGE_VERSION`
(7), `MIRAGE_REALITY_ID` (REAL0), `MIRAGE_IS_REAL` (true), `MIRAGE_POLICY_ID` (1), `MIRAGE_CACHE_TTL_S` (30).
Bindings are read for the configured connection only; a request for another connection finds no bound table and
is denied. Over stdio there are no headers, so every request is refused while it is on.

## Jeen Metadata integration
Jeen Metadata holds the mapping: table -> Mirage entity, location columns, filter columns. Administrators
declare it (`PUT /api/rls/data-bindings`, branch `feat/row-security-bindings` in jeen-metadata; no UI yet) and
`jeen_bindings.py` reads it (`GET /api/governance/bindings`). A table without a binding can't be queried. The
two sides are tested against the same JSON shape, not yet run together.

### What else Jeen Metadata has, and whether to use it
| Feature | What it is | Use here |
|---|---|---|
| Security tab + ADR 0012 decide API | Its own row filters, masks, groups; enforced for PostgreSQL only | Not as the source: Mirage decides. No spatial operator; Trino has no verifier. |
| Catalog tags | Free-form, any editor; governed keys limit values and can require admin to assign | Suggestions only. They are documented as gating nothing. |
| Profiling (`geo_subtype`, `geo_srids`) | Observed geometry type and reference system | Suggest location columns; warn when the SRID isn't 4326. |
| Sensitivity classification | Per column | Flag tables that look sensitive and have no binding. |
| Connection grants (view/edit/edit_data) | Who may edit a connection | There is no per-table owner to authenticate. |

### Suggestions and coverage
Built in jeen-metadata (`GET /api/rls/data-bindings/suggestions`, administrators, no UI): tables with no binding,
likely location and permission columns, sensitive columns, and stale bindings. It saves nothing: a person
confirms each with `PUT`, because a wrong guess would filter on the wrong column and still look correct.
Matching is by type, English column names and geometry profiling, so expect misses.

### Proposed next (not built, needs team decisions)
1. **A screen** for reviewing and confirming suggestions.
2. **Who declares.** Today: administrators. "The table owner declares" needs an owner the system can
   authenticate; the catalog's `owner` annotation is plain text. Options: admins assign owners, or owners
   propose and admins approve. Removing or loosening a binding should need approval.
3. **Generation side:** hide unbound tables and sample values of restricted ones from the model.

## What is NOT covered yet (do not treat this as secure access control)
1. **Identity, partly.** `agent/row_security/identity.py` wraps `chat_with_agent` and `deep_agent`: with row
   security on, the user is the one a caller names in `x-jeen-user-id` **together with** the shared service secret
   (`x-jeen-mcp-service-secret`, setting `MCP_SERVICE_SECRET`), the convention of `mcp-client-service`. A user
   header without the secret, a wrong secret, the `user_id` argument and anything the model writes name nobody; no
   verified user = the tool does not run. Checked over real HTTP and from threads and tasks. **Not done:** verifying
   a user's own JWT (needs a JWT library the agent lacks: a dependency decision), the start-up call to `enable()`
   with a Mirage provider (waits for the Mirage docs), and the policy provider is not connection-aware: bindings
   are per connection in Jeen, `policy_for(principal)` takes none. `suggest_fixes` and saved threads are not under
   the wrapper.
2. **Data that reaches the model or user without a query:** catalog sample values and top values in prompts,
   value search, profiles, saved threads, traces, stored result files. Each must be withheld or filtered for
   restricted tables.
3. **Generation side:** the catalog is filtered (above). Still to do: value search, table profiles and sample rows
   for restricted tables, and the format of the real Jeen catalog beyond what the repo's own parser reads.
4. **Other clients:** code that connects to Trino without `core.trino` (e.g. `backend/app/infra_init.py`), and
   anyone with the service credentials, is not restricted. Only Trino-side control could do that.
5. **Trino versions:** the no-leak behaviour of filtered subqueries is tested, not guaranteed. Run the live
   tests on the production version. A query failing or not can still reveal one bit if a future optimiser
   evaluates a caller predicate first.
6. Timing and result-size inference; aggregates over permitted rows are allowed.
7. Connectors other than memory/tpch are untested (name case, pushdown, IO plan contents).
8. Boundary rule: `ST_Contains` excludes points on the edge. Rows without coordinates are excluded.

## Cost (laptop, 1.5M-row table, median of 9)
| | ms |
|---|---|
| enforcement off, no filter | 28 |
| on, user unrestricted | 55 |
| off, hand-written area filter | 99 |
| on, same area from policy | 109 |

The fixed cost is two metadata round trips per query (rewrite itself about 1 ms). Cacheable if it matters.

## Next steps
1. Team review of this design and the assumed filter format; get the Mirage API documentation.
2. Rest of identity: JWT path, per-request connection (start-up wiring is done: see "Turning it on").
3. Withhold samples/profiles/value search for restricted tables (the catalog is filtered; see above).
4. Check the user context survives LangGraph and thread pools (if it is
   lost, queries are refused, not run unfiltered).
5. Run the authorization dataset (`agent/demo/row_security/authorization_dataset.py`, 88 items) through
   jarvis-evaluation-service (branch `feat/authorization-evaluation`, its `docs/authorization-evaluation.md`). That
   needs the agent to act as the item's principal, i.e. step 2.
6. A deliberate answer to "answered from no table" in the reviewer (the code notice is a floor, not a fix).

## Tests
    docker run --rm -p 58080:8080 trinodb/trino:443
    cd agent && RLS_TRINO_PORT=58080 uv run pytest tests/row_security
Set `MIRAGE_MOCK_URL` to run the adapter against the team's WireMock.

## End-to-end with a real model (`agent/demo/row_security/e2e_llm.py`)
Runs the real structured or deep agent (`E2E_AGENT=deep`), the team's Langfuse prompts (read only, tracing off),
a real model and Trino with enforcement on, as each demo user, over the invented data. Needs `LLM_API_KEY`,
`LLM_BASE_URL`, `LLM_MODEL`, `LANGFUSE_*` in the environment (never in the repo). Jeen Metadata's catalog and
value search are replaced by the demo tables, Mirage by the demo stub, and every other host is blocked.
Each answered run is checked by running the model's own SQL over a schema that holds only the user's permitted
rows. Not the evaluation service; that part is still to do.
