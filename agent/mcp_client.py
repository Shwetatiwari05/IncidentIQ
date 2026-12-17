"""Connects the agent to the IncidentIQ MCP server and turns its tools into LLM tool definitions."""
import re
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parent.parent
SERVER = ROOT / "mcp_server" / "server.py"

READ_TOOLS = {"get_service_topology", "get_recent_deploys", "find_similar_incidents",
              "query_logs", "get_metrics"}
WRITE_TOOLS = {"rollback_deploy", "restart_service"}
MAX_RESULT_CHARS = 4000  # keeps each tool result small for the LLM
EVIDENCE = re.compile(r'"evidence_id":\s*"([^"]+)"')


class MCPTools:
    def __init__(self, session: ClientSession):
        self.session = session
        self.specs: list[dict] = []

    async def load(self):
        """Read the tool list from the server and convert it to the format the LLM expects."""
        listed = await self.session.list_tools()
        self.specs = [{"type": "function",
                       "function": {"name": t.name,
                                    "description": t.description or "",
                                    "parameters": t.inputSchema}}
                      for t in listed.tools]

    def specs_for(self, names: set[str]) -> list[dict]:
        return [s for s in self.specs if s["function"]["name"] in names]

    async def call(self, name: str, args: dict) -> str:
        """Run a tool on the MCP server and return its result as text."""
        result = await self.session.call_tool(name, args)
        text = "\n".join(block.text for block in result.content if getattr(block, "text", None))
        if result.isError:
            return f"ERROR: {text}"
        return text[:MAX_RESULT_CHARS]


def evidence_ids(text: str) -> list[str]:
    """All evidence IDs that appear in a tool result."""
    return EVIDENCE.findall(text)


@asynccontextmanager
async def connect():
    """Start the MCP server once and keep the connection open for the whole investigation."""
    params = StdioServerParameters(command=sys.executable, args=[str(SERVER)], cwd=str(ROOT))
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = MCPTools(session)
            await tools.load()
            yield tools