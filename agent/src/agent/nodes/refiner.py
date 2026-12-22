import json
import re
import asyncio
import logging
from langchain_core.runnables.config import RunnableConfig
from agent.utils.redis_publisher import publish_node_event
from agent.state import AgentState
from agent.utils.query_result import context_rows, count_note, count_text, result_view, run_query
from agent.config import settings
from agent.langfuse_client import langfuse_client
from langchain_core.prompts import ChatPromptTemplate
from agent.llm import get_llm
from langchain_core.output_parsers import JsonOutputParser
from agent.utils.sql import clean_sql, normalize_sql
from agent.utils.esca import get_esca_client
from agent.utils.serialization import json_serial
import datetime
from agent.services.enrichment_orchestrator import EnrichmentOrchestrator
from agent.services.enrichment_models import AgentSQLTable
from agent.row_security import refusal_key

logger = logging.getLogger(__name__)


def build_refiner_schema_context(state: AgentState) -> str:
    catalog = state.get("jeen_catalog")
    if catalog:
        return catalog
    return "No schema context available."


JEEN_METADATA_FIELD_VALUES_ALL = "— values (all):"


def _complete_values(description: str) -> list[str] | None:
    """The column's full value list when the catalog marks it complete (`— values (all): 'a', 'b'`), else None."""
    idx = description.find(JEEN_METADATA_FIELD_VALUES_ALL)
    if idx == -1:
        return None
    values = [v.replace("''", "'") for v in re.findall(r"'((?:[^']|'')*)'", description[idx + len(JEEN_METADATA_FIELD_VALUES_ALL):])]
    if not values or any(v.endswith("…") for v in values):  # truncated values can't be compared
        return None
    return values


def parse_jeen_catalog_tables(jeen_catalog: str) -> tuple[dict, list[AgentSQLTable]]:
    """Parse schema dictionary and AgentSQLTable list from jeen_catalog markdown."""
    schema: dict = {}
    tables: list[AgentSQLTable] = []
    if not jeen_catalog:
        return schema, tables

    table_pattern = r'^\"?([^\".\s]+)\"?\.\"?([^\".\s]+)\"?\.\"?([^\":\s]+)\"?:?\s*(.*)$'
    col_pattern = r'^\s*-\s*\"?([^\"]+)\"?\s*\(([^)]+)\):?\s*(.*)$'

    current_tbl = None

    for line in jeen_catalog.splitlines():
        tbl_match = re.match(table_pattern, line.strip())
        if tbl_match:
            cat, sch, tbl, desc = tbl_match.groups()
            if cat.lower() == "catalog" and tbl.lower() == "table":
                continue
                
            current_tbl = f'"{cat}"."{sch}"."{tbl}"'
            schema[tbl] = {}
            schema[current_tbl] = {}
            
            tables.append(AgentSQLTable(
                name=current_tbl,
                description=desc.strip(),
                columns={}
            ))
            continue
            
        if current_tbl:
            col_match = re.match(col_pattern, line.strip())
            if col_match:
                c_name, c_type, c_desc = col_match.groups()
                
                col_tags = {}
                
                # Split tags part and rest of description
                colon_idx = c_desc.find(': ')
                if colon_idx != -1:
                    tags_part = c_desc[:colon_idx]
                    rest_part = c_desc[colon_idx+2:]
                else:
                    tags_part = c_desc
                    rest_part = ""
                    if c_desc.endswith(':'):
                        tags_part = c_desc[:-1]

                # Parse tags
                blocks = re.findall(r'\[(.*?)\]', tags_part)
                for block in blocks:
                    parts = block.split(',')
                    for part in parts:
                        if '=' in part:
                            k, v = part.split('=', 1)
                            col_tags[k.strip()] = v.strip()
                            
                # Parse description and profile
                desc_str = rest_part.strip()
                profile_str = ""
                
                profile_idx = rest_part.find('— profile:')
                if profile_idx != -1:
                    desc_str = rest_part[:profile_idx].strip()
                    profile_str = rest_part[profile_idx + len('— profile:'):].strip()
                
                schema[current_tbl][c_name] = c_type.lower()
                schema[current_tbl.split(".")[-1].strip('"')][c_name] = c_type.lower()
                
                semantic_type = col_tags.get("semantic_type", "")
                null_ratio = col_tags.get("null_ratio", "")
                cardinality_ratio = col_tags.get("cardinality_ratio", "")
                distinct_count = col_tags.get("distinct_count", "")
                
                # Merge into the column dictionary
                col_dict = {
                    "column_type": c_type.lower(),
                    "semantic_type": semantic_type,
                    "null_ratio": null_ratio,
                    "cardinality_ratio": cardinality_ratio,
                    "distinct_count": distinct_count,
                    "description": desc_str,
                    "profile": profile_str,
                    "values_all": _complete_values(desc_str),
                }
                
                tables[-1].columns[c_name] = col_dict

    return schema, tables


async def enrich_context_node(state: AgentState, config: RunnableConfig | None = None):
    """Entry point: enriches the query."""
    thread_id = config.get("configurable", {}).get("thread_id", "") if config else ""
    await publish_node_event(thread_id, "enrich_context")

    sql = state.get("sql_query")
    jeen_catalog = state.get("jeen_catalog") or ""
    if jeen_catalog and sql:
        try:
            schema, tables = parse_jeen_catalog_tables(jeen_catalog)
            if tables:
                refined_sql, plan, enriched = await EnrichmentOrchestrator.enrich_query(
                    user_request=state.get("user_query"),
                    initial_sql=sql,
                    schema=schema,
                    tables=tables,
                    config=config,
                )
                
                filter_enrichments = []
                if plan and plan.enrichment_details:
                    for tf in plan.enrichment_details:
                        if tf.changed_filter:
                            filter_enrichments.append(tf.model_dump())
                
                if enriched and refined_sql:
                    logger.info(
                        "Category Enrichment successfully refined query filters in refiner."
                    )
                    sql = refined_sql
                    
                return {"sql_query": sql, "execution_path": ["enrich_context"], "filter_enrichments": filter_enrichments}
        except Exception as e:
            logger.error(
                f"Category Enrichment failed in enrich_context_node: {e}", exc_info=True
            )

    return {"sql_query": sql, "execution_path": ["enrich_context"], "filter_enrichments": []}


async def agent_node(state: AgentState, config: RunnableConfig | None = None):
    """Central LLM reasoning node."""
    thread_id = config.get("configurable", {}).get("thread_id", "") if config else ""
    await publish_node_event(thread_id, "agent")
    execution_path = state.get("execution_path") or []

    if state.get("access_denied"):  # refused twice for the same table: no model call can change that
        return {"execution_path": ["agent"]}

    count = state.get("refinement_count", 0)
    runtime_flags = state.get("runtime_flags") or {}
    max_iterations = int(
        runtime_flags.get("MAX_REFINER_ITERATIONS", settings.MAX_REFINER_ITERATIONS)
    )

    prev_node = execution_path[-1] if execution_path else None

    trino_error = state.get("trino_error") or ""
    satisfaction_failures = state.get("satisfaction_failures")

    current_error = trino_error
    if satisfaction_failures:
        if current_error:
            current_error += "\nSatisfaction Check Failed: " + "; ".join(satisfaction_failures)
        else:
            current_error = "Satisfaction Check Failed: " + "; ".join(satisfaction_failures)

    # ── Build escalation error message (includes history for logging) ──
    attempt_history = state.get("attempt_history") or []
    error_msg = current_error
    if attempt_history:
        history_lines = []
        for entry in attempt_history[-4:]:
            status = "Success" if entry.get("success") else "Failed"
            history_lines.append(f"[{status}] SQL: {entry.get('sql', 'N/A')} | Error: {entry.get('error', 'None')} | Rows: {entry.get('row_count', 'N/A')}")
        error_msg += "\n\nRecent attempts:\n" + "\n".join(history_lines)

    if count >= max_iterations:
        return {
            "escalation_reason": f"Refiner exhausted {max_iterations} iterations. Last error: {error_msg}",
            "execution_path": ["agent"],
        }

    prompt_key = settings.LANGFUSE_PROMPT_REFINER
    try:
        langfuse_prompt = langfuse_client.get_prompt(prompt_key)
        prompt = ChatPromptTemplate.from_messages(langfuse_prompt.get_langchain_prompt())
    except Exception as e:
        logger.error(f"Failed to load refiner prompt '{prompt_key}' from Langfuse: {e}")
        raise RuntimeError(f"Could not load refiner prompt '{prompt_key}' from Langfuse: {e}") from e

    _llm = get_llm("refiner", runtime_flags=runtime_flags)
    chain = prompt | _llm

    schema_context = build_refiner_schema_context(state)

    import datetime

    current_time = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # Inject enrichments into the context instruction
    query_enrichments = state.get("query_enrichments") or []
    filter_enrichments = state.get("filter_enrichments") or []
    
    all_enrichments = {
        "query_enrichments": query_enrichments,
        "filter_enrichments": filter_enrichments
    }
    
    enriched_instruction = ""
    if query_enrichments or filter_enrichments:
        enriched_instruction = (
            f"[QUERY & FILTER ENRICHMENTS]\n"
            f"Note: Ensure you do NOT undo any structural filter mappings present in filter_enrichments.\n"
            f"{json.dumps(all_enrichments, indent=2)}"
        )
    if langfuse_client and langfuse_client.get_current_trace_id():
        try:
            langfuse_client._create_trace_tags_via_ingestion(
                trace_id=langfuse_client.get_current_trace_id(),
                tags=["schema_context_injected=True", "step=refiner"],
            )
        except Exception as e:
            logger.warning(f"Failed to create Langfuse trace tags: {e}")

    # ── Build attempt_history string for the prompt (separate from current error) ──
    attempt_history_str = "No previous attempts."
    if attempt_history:
        history_lines = []
        for entry in attempt_history[-4:]:
            iteration = entry.get("iteration", "?")
            success = entry.get("success", False)
            status_icon = "Success" if success else "Failed"
            line = f"Attempt {iteration} [{status_icon}]: {entry.get('sql', 'N/A')}"
            if entry.get("error"):
                line += f"\n   Error: {entry['error']}"
            if success:
                line += f"\n   Rows returned: {entry.get('row_count', '?')}"
            history_lines.append(line)
        attempt_history_str = "\n\n".join(history_lines)

    # Prepare variables matching the prompt template
    has_executed = state.get("current_result_row_count") is not None or bool(trino_error)
    invoke_vars = {
        "schema": schema_context,
        "user_request": state.get("user_query") or "",
        "location_wkt_instruction": state.get("location_wkt_instruction") or "",
        "current_time": current_time,
        "initial_query": state.get("sql_query") or "",
        "current_agent_query": state.get("sql_query") or "",
        "enriched_instruction": enriched_instruction,
        "current_result_success": "True" if has_executed and not current_error else ("False" if has_executed else "No Previous Execution"),
        "current_result_error": current_error or "",
        "current_result_row_count": state.get("current_result_row_count", ""),
        "current_result_data": state.get("current_result_data", ""),
        "attempt_history": attempt_history_str,
    }

    response = await chain.ainvoke(invoke_vars)
    
    parser = JsonOutputParser()
    try:
        parsed_json = parser.parse(response.content)
    except Exception as e:
        logger.error(f"Failed to parse JSON from Refiner LLM: {e}\nContent: {response.content}")
        return {
            "satisfaction_failures": [f"Refiner failed to output valid JSON: {e}"],
            "execution_path": ["agent"],
            "refinement_count": count + 1,
            "sql_query": state.get("sql_query") or "",
        }

    status = parsed_json.get("status", "")
    is_satisfied = status == "SATISFIED"
    
    raw_sql = parsed_json.get("sql_query", "")
    if raw_sql:
        new_sql = clean_sql(raw_sql)
    else:
        new_sql = state.get("sql_query") or ""

    if is_satisfied and normalize_sql(new_sql) != normalize_sql(state.get("executed_sql")):
        # SATISFIED counts only for the SQL that last ran successfully: its rows are what the user gets.
        # A revised (or failed) SQL is executed first and reviewed again (the refiner prompt asks the same).
        logger.warning("Refiner marked an SQL SATISFIED that has not run successfully; executing it first.")
        is_satisfied = False
        
    if is_satisfied:
        sql_explanation = parsed_json.get("final_translation") or state.get("sql_explanation", "")
    else:
        sql_explanation = state.get("sql_explanation", "")

    if langfuse_client and langfuse_client.get_current_trace_id():
        try:
            langfuse_client.update_current_span(
                metadata={
                    "refiner_reasoning": parsed_json.get("reasoning"),
                    "intent_checklist": parsed_json.get("intent_match_checklist"),
                }
            )
        except Exception as e:
            logger.warning(f"Failed to append reasoning to span: {e}")

    return {
        "sql_query": new_sql,
        "refinement_count": count + 1,
        "satisfaction_failures": None,
        "is_satisfied": is_satisfied,
        "sql_explanation": sql_explanation,
        "execution_path": ["agent"],
        "refiner_reasoning": parsed_json.get("reasoning"),
    }


async def trino_exec_node(state: AgentState, config: RunnableConfig | None = None):
    """Executes query against Trino."""
    thread_id = config.get("configurable", {}).get("thread_id", "") if config else ""
    await publish_node_event(thread_id, "trino_exec")
    attempt_history = list(state.get("attempt_history") or [])
    sql = state.get("sql_query")
    iteration = (state.get("refinement_count") or 0) + 1
    runtime_flags = state.get("runtime_flags") or {}
    import re

    from agent.utils.sql import resolve_wkt_polygons
    # ── Map WKT placeholders and before Trino execution ──
    locations_dict = state.get("locations_dict")
    sql = resolve_wkt_polygons(sql, locations_dict)


    try:
        result = await asyncio.to_thread(run_query, sql)  # first rows kept, all counted (agent.utils.query_result)
        success = result.success
        trino_error = result.error_message or "Unknown Trino error"
        if not success:
            attempt_history.append({
                "iteration": iteration,
                "sql": state.get("sql_query"),
                "success": False,
                "error": trino_error,
                "row_count": None,
            })
    except Exception as e:
        success = False
        trino_error = str(e)
        attempt_history.append({
            "iteration": iteration,
            "sql": state.get("sql_query"),
            "success": False,
            "error": trino_error,
            "row_count": None,
        })
        result = None

    if not success:
        refused = refusal_key(trino_error)
        repeated = refused and any(refusal_key(a.get("error")) == refused for a in attempt_history[:-1])
        return {
            "access_denied": refused if repeated else None,
            "sql_query": state.get("sql_query"),
            "trino_error": trino_error,
            "last_error": trino_error,
            "attempt_history": attempt_history,
            "execution_path": ["trino_exec"],
            "current_result_row_count": None,
            "current_result_data": None,
            # No result belongs to the current SQL any more (never show an earlier query's rows)
            "executed_sql": None,
            "final_result": None,
            "inline_result_rows": None,
            "inline_result_columns": None,
            "raw_data_ref": None,
        }
    else:
        raw_ref = None
        esca_write_failed = False
        final = result_view(result)  # what the user gets: up to RESULT_MAX_ROWS rows + the total
        inline_result_rows = final["rows"]
        inline_result_columns = final["columns"]
        total_text = count_text(final["total_rows"], final["total_rows_exact"])
        sample = context_rows(inline_result_rows)  # what the LLMs see: up to CONTEXT_MAX_ROWS rows

        # Log successful attempt to history
        attempt_history.append({
            "iteration": iteration,
            "sql": state.get("sql_query"),
            "success": True,
            "error": None,
            "row_count": total_text,
        })

        esca_write_enabled = (
            str(
                runtime_flags.get("ESCA_WRITE_ENABLED", settings.ESCA_WRITE_ENABLED)
            ).lower()
            == "true"
        )

        if esca_write_enabled:
            try:
                # The first RESULT_MAX_ROWS rows, with the result's total (not the whole result)
                payload_data = {"columns": inline_result_columns, "rows": inline_result_rows,
                                "total_rows": final["total_rows"], "total_rows_exact": final["total_rows_exact"]}
                payload = json.dumps(payload_data, default=json_serial).encode()
                async with get_esca_client() as client:
                    res = await client.save_data(payload)
                    raw_ref = res.get("esca_id")
            except Exception as e:
                esca_write_failed = True
                error_msg = f"ESCA write failed: {e}"
                if langfuse_client and langfuse_client.get_current_trace_id():
                    langfuse_client.update_current_span(
                        level="WARNING", status_message=error_msg
                    )
                logging.warning(error_msg)
                # ESCA is an optional output store — do not crash the agent.
                # The query result is still available as inline_result_rows/columns.

        return {
            "sql_query": state.get("sql_query"),
            "trino_error": None,
            "last_error": None,
            "raw_data_ref": raw_ref,
            "esca_write_failed": esca_write_failed,
            "inline_result_rows": inline_result_rows,
            "inline_result_columns": inline_result_columns,
            "final_result": final,
            "executed_sql": state.get("sql_query"),  # the SQL these results belong to (before WKT resolution)
            "attempt_history": attempt_history,
            "execution_path": ["trino_exec"],
            "current_result_row_count": total_text,
            "current_result_data": count_note(len(sample), final["total_rows"], final["total_rows_exact"]) + "\n"
            + str([inline_result_columns] + sample),
        }
