"""Step 8a check: connect to the MCP server, give the read tools to the LLM,
and let the LLM choose a tool for one question.

Run: python agent/check_setup.py
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from langchain_core.messages import HumanMessage  # noqa: E402

from agent.llm import MODEL, get_llm  # noqa: E402
from agent.mcp_client import READ_TOOLS, connect, evidence_ids  # noqa: E402

QUESTION = "The payment service seems slow. Check its current p95 latency."


async def main():
    async with connect() as tools:
        print("Tools from MCP:", [s["function"]["name"] for s in tools.specs])

        llm = get_llm().bind_tools(tools.specs_for(READ_TOOLS))
        print(f"\nAsking {MODEL}: {QUESTION}")
        reply = await llm.ainvoke([HumanMessage(QUESTION)])

        if not reply.tool_calls:
            print("LLM answered without using a tool:", reply.content)
            return
        for call in reply.tool_calls:
            print(f"\nLLM chose: {call['name']}({call['args']})")
            result = await tools.call(call["name"], call["args"])
            print("Result:", result[:500])
            print("Evidence IDs:", evidence_ids(result))


if __name__ == "__main__":
    asyncio.run(main())