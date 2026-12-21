import json
import logging

logger = logging.getLogger(__name__)
from langchain_core.runnables.config import RunnableConfig
from agent.utils.redis_publisher import publish_node_event
from agent.state import AgentState
from langchain_core.prompts import ChatPromptTemplate
from agent.config import settings
from agent.langfuse_client import langfuse_client
from agent.llm import get_llm
from agent.utils.esca import get_esca_client
from agent.utils.query_result import context_rows, count_note, count_text, drop_markdown_tables, result_table_markdown
from agent.utils.serialization import json_serial
from agent.row_security import notice

async def get_esca_preview(esca_id: str, limit: int | None = None) -> str:
    """Load data from Esca and return a preview of the columns and the rows."""
    if not esca_id:
        return "No data reference found."

    try:
        async with get_esca_client() as client:
            data_bytes = await client.load_head(esca_id)
            data = json.loads(data_bytes.decode())

            columns = data.get("columns", [])
            rows = data.get("rows", [])
            total_rows = data.get("total_rows", len(rows))  # the stored rows are the first ones only

            # Take a slice of the rows to avoid context overload if limit is provided
            preview_rows = rows[:limit] if limit is not None else rows


            preview_info = {
                "columns": columns,
                "preview_rows": preview_rows,
                "preview_count": len(preview_rows),
                "total_rows": total_rows
            }
            return json.dumps(preview_info, default=json_serial, indent=2)
    except Exception as e:
        logger.error(f"Error retrieving data preview from Esca: {e}")
        return "Data preview is currently unavailable."


async def finalizer_node(state: AgentState, config: RunnableConfig | None = None):
    """Summarize data using the unified Hebrew finalizer prompt."""
    thread_id = config.get("configurable", {}).get("thread_id", "") if config else ""
    await publish_node_event(thread_id, "finalizer")

    raw_data_ref = state.get("raw_data_ref")
    final_result = state.get("final_result")
    runtime_flags = state.get("runtime_flags") or {}
    llm = get_llm("finalizer", runtime_flags=runtime_flags)

    if final_result is not None:
        # The LLM sees up to CONTEXT_MAX_ROWS rows and the total; the user gets the table (below).
        preview_rows = context_rows(final_result["rows"])
        preview_str = json.dumps({
            "columns": final_result["columns"],
            "preview_rows": preview_rows,
            "preview_count": len(preview_rows),
            "total_rows": count_text(final_result["total_rows"], final_result["total_rows_exact"]),
            "note": count_note(len(preview_rows), final_result["total_rows"], final_result["total_rows_exact"]),
        }, default=json_serial, indent=2)
    else:
        preview_str = await get_esca_preview(raw_data_ref, limit=settings.CONTEXT_MAX_ROWS)

    prompt_name = settings.LANGFUSE_PROMPT_FINALIZER
    langfuse_prompt = langfuse_client.get_prompt(prompt_name)
    prompt_finalizer = ChatPromptTemplate.from_messages(
        langfuse_prompt.get_langchain_prompt()
    )

    from agent.utils.sql import resolve_wkt_polygons
    sql_query = state.get("sql_query") or ""
    locations_dict = state.get("locations_dict")
    
    final_sql_query = resolve_wkt_polygons(sql_query, locations_dict)

    chain = prompt_finalizer | llm
    response = await chain.ainvoke(
        {
            "user_request": state.get("user_query") or "",
            "sql_query": sql_query,
            "sql_translation": state.get("sql_explanation") or "",
            "sql_results": preview_str,
        }
    )

    summary = response.content
    if final_result is not None and final_result["columns"]:
        # The user's table is Trino's rows; a table the LLM typed anyway (its prompt says not to) is dropped
        summary = f"{drop_markdown_tables(summary)}\n\n{result_table_markdown(final_result)}"

    if permissions_note := notice():  # added by code, whatever the model wrote about completeness
        summary = f"{summary}\n\n{permissions_note}"

    return {
        "summary": summary,
        "sql_query": final_sql_query,
        "sql_explanation": state.get("sql_explanation", ""),
        "execution_path": ["finalizer"],
    }
