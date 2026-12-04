"""End-to-end check: start the real server over stdio and call verify_math through MCP."""

import asyncio
import json
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main() -> None:
    params = StdioServerParameters(command=sys.executable, args=["-m", "verifier_mcp.server"])
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        res = await s.call_tool("verify_math", {"expression": "(x+1)**2 = x**2+2*x+1"})
        out = json.loads(res.content[0].text)
        assert out["verified"] is True, out
        res = await s.call_tool("verify_sql", {
            "setup_sql": "CREATE TABLE t (x INT); INSERT INTO t VALUES (1), (2);",
            "query": "SELECT SUM(x) FROM t", "expected_rows": [[3]],
        })
        sql = json.loads(res.content[0].text)
        assert sql["ok"] is True, sql
        print("stdio smoke test OK:", out["detail"], "| sql:", sql["rows"])


if __name__ == "__main__":
    asyncio.run(main())
