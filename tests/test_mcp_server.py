"""Tests for the MCP server. They use a small temporary database and no AI model.

Run:  python -m pytest tests
"""
import asyncio
import sqlite3
import sys
from pathlib import Path

import pytest
from mcp import Client

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import database        # noqa: E402
import mcp_server      # noqa: E402


def receipt(merchant, date, total, items, flags=()):
    return {"image": f"{merchant}.jpg", "file_hash": None, "flags": list(flags),
            "data": {"merchant": merchant, "date": date, "total": total, "currency": "EUR",
                     "items": items}}


@pytest.fixture
def test_db(tmp_path, monkeypatch):
    path = tmp_path / "expenses.db"
    monkeypatch.setattr(database, "DB_PATH", str(path))
    monkeypatch.setenv("EXPENSES_DB", str(path))
    database.create_tables()
    milk = {"name": "Milch", "english_name": "milk", "category": "dairy_eggs", "quantity": 1, "price": 1.10}
    chips = {"name": "Chips", "english_name": "chips", "category": "snacks_sweets", "quantity": 1, "price": 2.00}
    database.save_result(receipt("REWE", "03.11.26", 3.10, [milk, chips]))
    database.save_result(receipt("REWE", "03.11.26", 3.10, [milk, chips]))          # scanned twice
    database.save_result(receipt("LIDL", "10.11.26", 1.10, [milk]))
    database.save_result(receipt("ALDI", "12.11.26", 9.99, [], flags=["unclear total"]))  # needs review
    return path


def call(tool, args=None):
    async def run():
        async with Client(mcp_server.mcp) as client:
            return await client.call_tool(tool, args or {})
    return asyncio.run(run())


def test_lists_only_read_only_tools():
    async def run():
        async with Client(mcp_server.mcp) as client:
            return (await client.list_tools()).tools
    tools = {tool.name: tool for tool in asyncio.run(run())}
    assert {"run_select_query", "spending_summary", "possible_duplicates", "ask_expenses"} <= set(tools)
    assert all(tool.annotations.read_only_hint for tool in tools.values())


def test_spending_summary_counts_only_approved(test_db):
    result = call("spending_summary", {"month": "2026-11"}).structured_content
    assert result["total_euros"] == pytest.approx(7.30)       # 3.10 + 3.10 + 1.10, not the ALDI receipt
    assert result["receipts"] == 3
    assert result["by_category_euros"]["snacks_sweets"] == pytest.approx(4.00)


def test_finds_receipt_scanned_twice(test_db):
    duplicates = call("possible_duplicates").structured_content["result"]
    assert len(duplicates) == 1
    assert duplicates[0]["merchant"] == "REWE"
    assert duplicates[0]["copies"] == 2


def test_select_query_works(test_db):
    result = call("run_select_query", {"sql": "SELECT COUNT(*) FROM receipts"})
    assert not result.is_error
    assert result.structured_content["rows"] == [[4]]


def test_rejects_anything_but_select(test_db):
    result = call("run_select_query", {"sql": "DELETE FROM receipts"})
    assert result.is_error
    assert mcp_server.NOT_A_SELECT in result.content[0].text
    with sqlite3.connect(test_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] == 4


def test_connection_is_read_only_even_inside_a_select(test_db):
    sneaky = "WITH x AS (SELECT 1) DELETE FROM receipts"
    result = call("run_select_query", {"sql": sneaky})
    assert result.is_error
    with sqlite3.connect(test_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] == 4


def test_agent_retries_through_mcp_after_an_sql_error(test_db, monkeypatch):
    """The agent (ask_via_mcp.py) starts the real server as a subprocess.
    The AI model is replaced by fixed answers, so no Ollama is needed."""
    import ask
    import ask_via_mcp

    attempts = iter(["SELECT SUM(total_cents) FROM receipt",          # typo: table name
                     "SELECT SUM(total_cents) / 100.0 FROM receipts WHERE status = 'approved'"])
    seen_errors = []

    def fake_generate_sql(question, previous_sql=None, error=None):
        seen_errors.append(error)
        return next(attempts)

    monkeypatch.setattr(ask, "generate_sql", fake_generate_sql)
    monkeypatch.setattr(ask, "phrase_answer", lambda q, columns, rows: f"You spent {rows[0][0]:.2f} euros.")

    result = asyncio.run(ask_via_mcp.ask_via_mcp("How much did I spend?"))
    assert result["attempts"] == 2
    assert "no such table" in seen_errors[1]          # the MCP error reached the agent
    assert result["answer"] == "You spent 7.30 euros."


def test_agent_refuses_to_change_data(test_db, monkeypatch):
    import ask
    import ask_via_mcp

    monkeypatch.setattr(ask, "generate_sql", lambda *args, **kwargs: "DELETE FROM receipts")
    result = asyncio.run(ask_via_mcp.ask_via_mcp("Delete everything"))
    assert result["answer"] == ask.NOT_ALLOWED
