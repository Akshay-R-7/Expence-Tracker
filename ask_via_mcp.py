"""The chat agent from ask.py, but as an MCP client.

The local model still writes the SQL, but it no longer opens the database
itself: every query goes through the MCP server's run_select_query tool.
The server is started automatically as a subprocess.

Usage:  python ask_via_mcp.py How much did I spend at Rewe?
"""
import asyncio
import os
import sys
from pathlib import Path

from mcp import Client, StdioServerParameters

import ask
from mcp_server import NOT_A_SELECT

SERVER = Path(__file__).parent / "mcp_server.py"


def tool_error_text(result):
    return " ".join(getattr(part, "text", "") for part in result.content)


async def ask_via_mcp(question):
    result = {"question": question, "sql": None, "attempts": 0, "error": None, "answer": None}
    server = StdioServerParameters(command=sys.executable, args=[str(SERVER)], env=dict(os.environ))
    async with Client(server) as client:
        sql, error = None, None
        for attempt in range(1, ask.MAX_ATTEMPTS + 1):
            result["attempts"] = attempt
            sql = ask.generate_sql(question, sql, error)        # local model, as before
            result["sql"] = sql
            reply = await client.call_tool("run_select_query", {"sql": sql})
            if not reply.is_error:
                break
            error = tool_error_text(reply)
            result["error"] = error
            if NOT_A_SELECT in error:
                result["answer"] = ask.NOT_ALLOWED
                return result
        else:
            result["answer"] = ask.GAVE_UP
            return result

    data = reply.structured_content
    columns, rows = data["columns"], data["rows"]
    result["error"] = None
    if ask.is_empty(rows):
        result["answer"] = ask.NOTHING_FOUND
    else:
        result["answer"] = ask.phrase_answer(question, columns, rows)
    return result


if __name__ == "__main__":
    question = " ".join(sys.argv[1:])
    result = asyncio.run(ask_via_mcp(question))
    print("SQL:     ", result["sql"])
    print("Attempts:", result["attempts"])
    if result["error"]:
        print("Error:   ", result["error"])
    print("Answer:  ", result["answer"])
