"""Quick check of the MCP server: lists the tools and calls a few of them.

Run: python mcp_server/test_client.py
"""
import asyncio
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SERVER = Path(__file__).with_name("server.py")

CALLS = [
    ("get_recent_deploys", {"service": "gateway"}),
    ("get_metrics", {"service": "payment", "metric": "p95_latency"}),
    ("query_logs", {"service": "payment", "level": "WARN", "limit": 3}),
    ("find_similar_incidents", {"description": "gateway slow after a payment deploy", "k": 2}),
    ("rollback_deploy", {"service": "payment"}),  # confirm=False, so this is only a dry run
]


async def main():
    params = StdioServerParameters(command=sys.executable, args=[str(SERVER)])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            print("Tools:", [tool.name for tool in tools.tools])

            for name, args in CALLS:
                result = await session.call_tool(name, args)
                print(f"\n--- {name}({args})")
                for block in result.content:
                    print(block.text[:800])


if __name__ == "__main__":
    asyncio.run(main())