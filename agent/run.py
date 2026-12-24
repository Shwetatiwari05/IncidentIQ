"""Run the IncidentIQ agent on one alert, ask for approval before any fix,
and print each step and the final report.

Example: python agent/run.py --alert HighLatency --service gateway
"""
import argparse
import asyncio
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from langgraph.types import Command  # noqa: E402

from agent.graph import build_graph  # noqa: E402
from agent.mcp_client import connect  # noqa: E402
from guardrails import Budget  # noqa: E402

SUMMARIES = {
    "HighLatency": "p95 latency of {s} is above 1 second",
    "HighErrorRate": "more than 5% of requests to {s} fail with 5xx errors",
    "ServiceDown": "{s} is down and not reachable",
}


def show(node: str, update: dict):
    """Print a short line for each step so we can follow the agent."""
    if node == "plan":
        print("\n[plan]\n" + update["plan"])
    elif node == "investigator":
        message = update["messages"][-1]
        for call in message.tool_calls:
            print(f"\n[investigator] calls {call['name']}({call['args']})")
        if not message.tool_calls:
            print("\n[investigator] finished: " + str(message.content)[:300])
    elif node == "tools":
        for m in update["messages"]:
            print(f"   result: {m.content[:150]}")
    elif node == "conclude":
        rca = update["rca"]
        print(f"\n[conclude] root cause: {rca['root_cause_service']} ({rca['cause_type']})")
    elif node == "verify":
        v = update["verification"]
        print(f"\n[verify] verified={v['verified']} problems={v['problems']}"
              + ("  -> sending back to investigate" if v["retry"] else ""))
    elif node == "act":
        print(f"\n[act] {update['action_result']}")


async def ask_human(proposal: dict) -> bool:
    print("\n" + "-" * 60)
    print("APPROVAL NEEDED")
    print(f"  Action : {proposal['tool']} on {proposal['args']['service']}")
    print(f"  Reason : {proposal['reason']}")
    print(f"  Preview: {proposal['preview']}")
    answer = await asyncio.to_thread(input, "Approve this action? [y/N] ")
    return answer.strip().lower() == "y"


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--alert", default="HighLatency", choices=SUMMARIES)
    parser.add_argument("--service", default="gateway")
    args = parser.parse_args()

    alert = {"alertname": args.alert, "service": args.service,
             "summary": SUMMARIES[args.alert].format(s=args.service)}
    print("ALERT:", alert)

    async with connect() as tools:
        print("Warming up (loading models)...")
        await tools.call("find_similar_incidents", {"description": "warm up", "k": 1})
        await tools.call("query_logs", {"service": "payment", "limit": 1})  # loads guardrail models
        graph = build_graph(tools, Budget())  # budget clock starts after warm-up

        config = {"configurable": {"thread_id": str(uuid.uuid4())}, "recursion_limit": 60}
        inputs = {"alert": alert, "retries": 0}
        report = ""
        while True:
            paused = None
            async for chunk in graph.astream(inputs, config=config, stream_mode="updates"):
                for node, update in chunk.items():
                    if node == "__interrupt__":
                        paused = update[0].value   # the proposal sent by interrupt()
                    else:
                        show(node, update or {})
                        if node == "report":
                            report = update["report"]
            if paused is None:
                break
            approved = await ask_human(paused)
            inputs = Command(resume=approved)      # continue the graph from where it paused

    print("\n" + "=" * 60 + "\n" + report)


if __name__ == "__main__":
    asyncio.run(main())