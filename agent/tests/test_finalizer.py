import json
import pytest
from unittest.mock import AsyncMock, patch, MagicMock
from agent.nodes.finalizer import finalizer_node, get_esca_preview
from agent.state import AgentState


@pytest.mark.asyncio
async def test_finalizer_node_with_inline_results(mock_langfuse, mock_llm):
    state: AgentState = {
        "user_query": "כמה טיסות נחתו אתמול?",
        "sql_query": "SELECT count(*) FROM flights WHERE status = 'Landed'",
        "sql_explanation": "שאילתה הסופרת את מספר הטיסות שנחתו",
        "final_result": {"columns": ["flight_count"], "rows": [[42]], "total_rows": 1, "total_rows_exact": True},
        "raw_data_ref": None,
        "runtime_flags": {"ESCA_WRITE_ENABLED": False},
        "summary": "",
        "execution_path": [],
        "messages": [],
        "query_enrichments": [],
        "jeen_catalog": "",
        "trino_error": None,
        "refinement_count": 0,
        "allowed_tables": None,
        "allowed_statuses": None,
        "feedback": None,
        "rejection_category": None,
        "feedback_route": None,
        "non_interactive": False,
        "active_extractors": None,
        "active_skills": None,
        "loaded_skills": None,
        "last_error": None,
        "esca_write_failed": False,
        "attempt_history": None,
        "schema_explorer_retry_count": 0,
        "scoping_mode": "hybrid",
    }

    mock_response = MagicMock()
    mock_response.content = "אתמול נחתו 42 טיסות בסך הכל."

    with patch("agent.nodes.finalizer.ChatPromptTemplate.from_messages") as mock_from_messages:
        mock_chain = MagicMock()
        mock_chain.ainvoke = AsyncMock(return_value=mock_response)
        mock_from_messages.return_value.__or__.return_value = mock_chain

        res = await finalizer_node(state)

        # The LLM's summary, then the result table for the user
        assert res["summary"] == "אתמול נחתו 42 טיסות בסך הכל.\n\n| flight_count |\n|---|\n| 42 |"
        assert res["sql_explanation"] == "שאילתה הסופרת את מספר הטיסות שנחתו"
        assert res["execution_path"] == ["finalizer"]

        # Check call arguments
        call_args = mock_chain.ainvoke.call_args[0][0]
        assert call_args["user_request"] == "כמה טיסות נחתו אתמול?"
        assert call_args["sql_query"] == "SELECT count(*) FROM flights WHERE status = 'Landed'"
        assert call_args["sql_translation"] == "שאילתה הסופרת את מספר הטיסות שנחתו"

        sql_results = json.loads(call_args["sql_results"])
        assert sql_results["columns"] == ["flight_count"]
        assert sql_results["preview_rows"] == [[42]]
        assert sql_results["total_rows"] == "1"
        assert sql_results["note"] == "1 row."


@pytest.mark.asyncio
async def test_finalizer_node_with_top_10_preview(mock_langfuse, mock_llm, monkeypatch):
    """The LLM sees CONTEXT_MAX_ROWS rows and the real total; the user's table has all kept rows."""
    from agent.utils import query_result
    monkeypatch.setattr(query_result.settings, "CONTEXT_MAX_ROWS", 10)
    rows = [[i, f"Flight-{i}"] for i in range(25)]
    columns = ["id", "flight_code"]

    state: AgentState = {
        "user_query": "הצג טיסות",
        "sql_query": "SELECT id, flight_code FROM flights",
        "sql_explanation": "שליפת רשימת טיסות",
        "final_result": {"columns": columns, "rows": rows, "total_rows": 6000, "total_rows_exact": True},
        "raw_data_ref": None,
        "runtime_flags": {"ESCA_WRITE_ENABLED": False},
        "summary": "",
        "execution_path": [],
        "messages": [],
        "query_enrichments": [],
        "jeen_catalog": "",
        "trino_error": None,
        "refinement_count": 0,
        "allowed_tables": None,
        "allowed_statuses": None,
        "feedback": None,
        "rejection_category": None,
        "feedback_route": None,
        "non_interactive": False,
        "active_extractors": None,
        "active_skills": None,
        "loaded_skills": None,
        "last_error": None,
        "esca_write_failed": False,
        "attempt_history": None,
        "schema_explorer_retry_count": 0,
        "scoping_mode": "hybrid",
    }

    mock_response = MagicMock()
    mock_response.content = "להלן סיכום הטיסות."

    with patch("agent.nodes.finalizer.ChatPromptTemplate.from_messages") as mock_from_messages:
        mock_chain = MagicMock()
        mock_chain.ainvoke = AsyncMock(return_value=mock_response)
        mock_from_messages.return_value.__or__.return_value = mock_chain

        res = await finalizer_node(state)

        call_args = mock_chain.ainvoke.call_args[0][0]
        sql_results = json.loads(call_args["sql_results"])
        assert len(sql_results["preview_rows"]) == 10
        assert sql_results["preview_count"] == 10
        assert sql_results["total_rows"] == "6,000"
        assert sql_results["note"] == "6,000 rows in total; showing the first 10."
        assert res["summary"].count("| Flight-") == 25 and res["summary"].endswith("_מוצגות 25 מתוך 6,000 שורות._")


@pytest.mark.asyncio
async def test_get_esca_preview_success():
    mock_client = AsyncMock()
    mock_client.load_head.return_value = json.dumps({"columns": ["id"], "rows": [[1], [2]]}).encode()
    mock_cm = MagicMock()
    mock_cm.__aenter__.return_value = mock_client
    
    with patch("agent.nodes.finalizer.get_esca_client", return_value=mock_cm):
        res_str = await get_esca_preview("ref-123")
        res = json.loads(res_str)
        assert res["columns"] == ["id"]
        assert res["total_rows"] == 2
        assert len(res["preview_rows"]) == 2


@pytest.mark.asyncio
async def test_finalizer_node_esca_enabled_with_ref(mock_langfuse, mock_llm):
    state: AgentState = {
        "user_query": "q", "sql_query": "s", "sql_explanation": "e",
        "inline_result_rows": None, "inline_result_columns": None,
        "raw_data_ref": "ref-123", "runtime_flags": {"ESCA_WRITE_ENABLED": True},
        "messages": [], "execution_path": [], "summary": "", "query_enrichments": [], "jeen_catalog": "", "trino_error": None, "refinement_count": 0, "allowed_tables": None, "allowed_statuses": None, "feedback": None, "rejection_category": None, "feedback_route": None, "non_interactive": False, "active_extractors": None, "active_skills": None, "loaded_skills": None, "last_error": None, "esca_write_failed": False, "attempt_history": None, "schema_explorer_retry_count": 0, "scoping_mode": "hybrid",
    }
    
    mock_response = MagicMock()
    mock_response.content = "Summary"

    with patch("agent.nodes.finalizer.ChatPromptTemplate.from_messages") as mock_from_messages, \
         patch("agent.nodes.finalizer.get_esca_preview", new_callable=AsyncMock) as mock_get_preview:
        
        mock_get_preview.return_value = '{"columns": ["id"], "preview_rows": [[1]]}'
        mock_chain = MagicMock()
        mock_chain.ainvoke = AsyncMock(return_value=mock_response)
        mock_from_messages.return_value.__or__.return_value = mock_chain

        res = await finalizer_node(state)
        
        assert res["summary"] == "Summary"
        mock_get_preview.assert_called_once_with("ref-123", limit=10)
        
        call_args = mock_chain.ainvoke.call_args[0][0]
        assert call_args["sql_results"] == '{"columns": ["id"], "preview_rows": [[1]]}'


@pytest.mark.asyncio
async def test_finalizer_node_esca_enabled_no_ref(mock_langfuse, mock_llm):
    state: AgentState = {
        "user_query": "q", "sql_query": "s", "sql_explanation": "e",
        "inline_result_rows": None, "inline_result_columns": None,
        "raw_data_ref": None, "runtime_flags": {"ESCA_WRITE_ENABLED": True},
        "messages": [], "execution_path": [], "summary": "", "query_enrichments": [], "jeen_catalog": "", "trino_error": None, "refinement_count": 0, "allowed_tables": None, "allowed_statuses": None, "feedback": None, "rejection_category": None, "feedback_route": None, "non_interactive": False, "active_extractors": None, "active_skills": None, "loaded_skills": None, "last_error": None, "esca_write_failed": False, "attempt_history": None, "schema_explorer_retry_count": 0, "scoping_mode": "hybrid",
    }
    
    mock_response = MagicMock()
    mock_response.content = "Summary"

    with patch("agent.nodes.finalizer.ChatPromptTemplate.from_messages") as mock_from_messages:
        mock_chain = MagicMock()
        mock_chain.ainvoke = AsyncMock(return_value=mock_response)
        mock_from_messages.return_value.__or__.return_value = mock_chain

        await finalizer_node(state)
        
        call_args = mock_chain.ainvoke.call_args[0][0]
        assert call_args["sql_results"] == "No data reference found."


def test_resolve_wkt_polygons_unmasking():
    from agent.utils.sql import resolve_wkt_polygons

    sql = "SELECT * FROM events WHERE ST_Contains(ST_GeometryFromText(@khan_yunis_wkt@), ST_Point(lon, lat))"
    locations_dict = {
        "coords": {
            "khan_yunis_wkt": "'POLYGON ((34.2 31.3, 34.3 31.3, 34.3 31.4, 34.2 31.3))'"
        }
    }

    resolved = resolve_wkt_polygons(sql, locations_dict)
    assert "@khan_yunis_wkt@" not in resolved
    assert "'POLYGON ((34.2 31.3, 34.3 31.3, 34.3 31.4, 34.2 31.3))'" in resolved


@pytest.mark.asyncio
async def test_finalizer_handles_trino_values(mock_langfuse, mock_llm):
    """Rows hold dates and Decimals (SUM / AVG in Trino): the preview and the table must not break on them."""
    import datetime
    import decimal

    state = {"user_query": "q", "sql_query": "s", "sql_explanation": "e", "raw_data_ref": None, "runtime_flags": {},
             "final_result": {"columns": ["d", "avg"], "rows": [[datetime.date(2026, 11, 29), decimal.Decimal("2.50")]],
                              "total_rows": 1, "total_rows_exact": True}}
    mock_response = MagicMock()
    mock_response.content = "סיכום"
    with patch("agent.nodes.finalizer.ChatPromptTemplate.from_messages") as mock_from_messages:
        mock_chain = MagicMock()
        mock_chain.ainvoke = AsyncMock(return_value=mock_response)
        mock_from_messages.return_value.__or__.return_value = mock_chain
        res = await finalizer_node(state)
    sql_results = json.loads(mock_chain.ainvoke.call_args[0][0]["sql_results"])
    assert sql_results["preview_rows"] == [["2026-11-29", "2.50"]]
    assert "| 2026-11-29 | 2.50 |" in res["summary"]


@pytest.mark.asyncio
async def test_a_table_the_llm_writes_is_dropped_for_the_real_one(mock_langfuse, mock_llm):
    """The finalizer summarizes; the user's table is Trino's rows, so a table the LLM typed (here with a wrong
    currency) doesn't reach the user."""
    state = {"user_query": "q", "sql_query": "s", "sql_explanation": "e", "raw_data_ref": None, "runtime_flags": {},
             "final_result": {"columns": ["name", "revenue"], "rows": [["Willie", 13490.06]], "total_rows": 1,
                              "total_rows_exact": True}}
    mock_response = MagicMock()
    mock_response.content = "## סיכום\n\nWillie מוביל.\n\n### טבלה\n\n| שם | הכנסות (₪) |\n|---|---|\n| Willie | 13,490 |"
    with patch("agent.nodes.finalizer.ChatPromptTemplate.from_messages") as mock_from_messages:
        mock_chain = MagicMock()
        mock_chain.ainvoke = AsyncMock(return_value=mock_response)
        mock_from_messages.return_value.__or__.return_value = mock_chain
        res = await finalizer_node(state)
    assert res["summary"] == "## סיכום\n\nWillie מוביל.\n\n| name | revenue |\n|---|---|\n| Willie | 13490.06 |"
