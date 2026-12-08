"""MCP server for the expense tracker.

MCP (Model Context Protocol) is a standard way for AI assistants to use tools.
This file offers the expense database as a few read-only tools, so any
MCP client can use them: the local agent in ask_via_mcp.py, the MCP Inspector,
Claude Desktop, Claude Code or another MCP-compatible assistant.

Run it on its own (stdio):        python mcp_server.py
Open it in the MCP Inspector:     mcp dev mcp_server.py
"""
import os
import sqlite3
from pathlib import Path

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel

import ask
from categorizer import CATEGORY_HELP

MAX_ROWS = 50
NOT_A_SELECT = "Only SELECT queries are allowed."
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False)

mcp = MCPServer("expense-tracker")


# The shapes of the tool answers. MCP turns them into a schema the AI can read.
class QueryResult(BaseModel):
    columns: list[str]
    rows: list[list]


class MonthSummary(BaseModel):
    month: str
    total_euros: float
    receipts: int
    by_category_euros: dict[str, float]


class Duplicate(BaseModel):
    merchant: str
    date: str | None
    total_euros: float
    copies: int
    receipt_ids: list[int]


class Answer(BaseModel):
    answer: str | None
    sql: str | None
    attempts: int
    error: str | None


def db_uri():
    """Read-only URI of the database. Works no matter which folder the server is started from."""
    path = Path(os.environ.get("EXPENSES_DB", Path(__file__).parent / "expenses.db")).resolve()
    return path.as_uri() + "?mode=ro"


def query(sql, params=()):
    conn = sqlite3.connect(db_uri(), uri=True)
    try:
        cursor = conn.execute(sql, params)
        columns = [column[0] for column in cursor.description]
        rows = cursor.fetchmany(MAX_ROWS)
    finally:
        conn.close()
    return columns, rows


@mcp.tool(annotations=READ_ONLY)
def run_select_query(sql: str) -> QueryResult:
    """Run one read-only SQL SELECT query on the expense database and return
    the column names and up to 50 rows. Read the expenses://schema resource
    first to see the tables. Money is stored in cents."""
    if not sql.strip().lower().startswith(("select", "with")):
        raise ToolError(NOT_A_SELECT)
    try:
        columns, rows = query(sql)
    except sqlite3.Error as e:
        raise ToolError(f"SQL error: {e}") from e   # the agent reads this and fixes its query
    return QueryResult(columns=columns, rows=[list(row) for row in rows])


@mcp.tool(annotations=READ_ONLY)
def spending_summary(month: str) -> MonthSummary:
    """Spending for one month (format YYYY-MM, e.g. 2026-11): the total in euros,
    the number of receipts, and the amount per item category.
    Only approved receipts are counted."""
    _, total = query(
        "SELECT COALESCE(SUM(total_cents), 0), COUNT(*) FROM receipts "
        "WHERE status = 'approved' AND date LIKE ?",
        (month + "%",),
    )
    _, per_category = query(
        "SELECT COALESCE(i.category, 'uncategorised'), SUM(i.price_cents) FROM items i "
        "JOIN receipts r ON i.receipt_id = r.id "
        "WHERE r.status = 'approved' AND r.date LIKE ? "
        "GROUP BY 1 ORDER BY 2 DESC",
        (month + "%",),
    )
    total_cents, receipt_count = total[0]
    return MonthSummary(
        month=month,
        total_euros=total_cents / 100,
        receipts=receipt_count,
        by_category_euros={category: (cents or 0) / 100 for category, cents in per_category},
    )


@mcp.tool(annotations=READ_ONLY)
def possible_duplicates() -> list[Duplicate]:
    """Purchases that appear more than once (same store, date and total),
    ignoring rejected receipts. Useful for spotting receipts scanned twice."""
    _, rows = query(
        "SELECT merchant, date, total_cents, COUNT(*), GROUP_CONCAT(id) FROM receipts "
        "WHERE status != 'rejected' AND merchant IS NOT NULL "
        "GROUP BY merchant, date, total_cents HAVING COUNT(*) > 1"
    )
    return [
        Duplicate(merchant=m, date=d, total_euros=(cents or 0) / 100, copies=n,
                  receipt_ids=[int(x) for x in ids.split(",")])
        for m, d, cents, n, ids in rows
    ]


@mcp.tool(annotations=READ_ONLY)
def ask_expenses(question: str) -> Answer:
    """Answer a plain-English question about spending, e.g. 'How much did I spend
    at Rewe in November?'. The local AI model writes the SQL and the database
    calculates the exact answer."""
    ask.DB_URI = db_uri()          # make ask.py use the same database file
    result = ask.ask(question)
    return Answer(**{key: result[key] for key in ("answer", "sql", "attempts", "error")})


@mcp.resource("expenses://schema")
def schema() -> str:
    """The database tables and item categories."""
    categories = "\n".join(f"  {name}: {text}" for name, text in CATEGORY_HELP.items())
    return ask.SCHEMA_DESCRIPTION + "\nItem categories:\n" + categories


if __name__ == "__main__":
    mcp.run()
