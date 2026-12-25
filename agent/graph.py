"""IncidentIQ agent: a LangGraph workflow that investigates an alert with the MCP tools,
then asks a human before running any fix."""
import json
import operator
from typing import Annotated, Literal, TypedDict

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import interrupt
from pydantic import BaseModel, Field

from agent import prompts
from agent.llm import get_llm
from agent.mcp_client import READ_TOOLS, MCPTools, evidence_ids
from guardrails import Budget, BudgetExceeded

MAX_RETRIES = 1  # how many times verify may send the agent back to investigate


# ---------- shape of the final answer ----------

class Claim(BaseModel):
    statement: str = Field(description="One fact that supports the conclusion")
    evidence_id: str = Field(description="evidence_id copied exactly from the transcript")


class Action(BaseModel):
    tool: Literal["rollback_deploy", "restart_service", "none"]
    service: str = Field(default="", description="Service to act on; empty if tool is none")
    reason: str = ""


class RCA(BaseModel):
    root_cause_service: str
    cause_type: Literal["bad_deploy", "dependency_down", "bad_config",
                        "service_crash", "error_spike", "unknown"]
    summary: str = Field(description="Two or three sentences: what happened and why")
    claims: list[Claim]
    confidence: Literal["high", "medium", "low"]
    action: Action


# ---------- what the graph remembers between steps ----------

class State(TypedDict, total=False):
    alert: dict
    plan: str
    messages: Annotated[list, add_messages]       # new messages are appended
    evidence: Annotated[list[str], operator.add]  # every evidence_id the tools returned
    rollbacks: Annotated[list[str], operator.add] # deploy evidence IDs that are rollbacks (fixes)
    budget_exhausted: bool
    rca: dict
    verification: dict
    retries: int
    proposal: dict          # the fix shown to the human
    approved: bool          # the human's answer
    action_result: str      # what happened when the fix ran
    report: str


# ---------- helpers ----------

def rollback_ids(text: str) -> list[str]:
    """Evidence IDs of deploys in a tool result whose change is a rollback."""
    found = []
    for line in text.splitlines():
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if (isinstance(item, dict)
                and str(item.get("evidence_id", "")).startswith("deploy:")
                and "rollback" in str(item.get("change", "")).lower()):
            found.append(item["evidence_id"])
    return found


def render_transcript(messages: list) -> str:
    """Turn the investigation messages into plain text for the concluder."""
    parts = []
    for m in messages:
        if isinstance(m, ToolMessage):
            parts.append(f"RESULT of {m.name}:\n{m.content}")
        elif isinstance(m, AIMessage):
            for call in m.tool_calls:
                parts.append(f"AGENT CALLED {call['name']}({json.dumps(call['args'])})")
            if m.content:
                parts.append(f"AGENT: {m.content}")
        else:
            parts.append(m.content)
    return "\n\n".join(parts)


def render_report(state: dict, usage: dict) -> str:
    alert, rca, check = state["alert"], state["rca"], state["verification"]
    if check["verified"]:
        status = "verified (every claim is backed by evidence the tools returned)"
    else:
        status = "NOT verified: " + " ".join(check["problems"])

    lines = [f"# Incident report: {alert['alertname']} on {alert['service']}", "",
             f"**Root cause:** {rca['root_cause_service']} ({rca['cause_type']})",
             f"**Confidence:** {rca['confidence']}",
             f"**Evidence check:** {status}", "",
             "## Summary", rca["summary"], "", "## Evidence"]
    for claim in rca["claims"]:
        mark = "✗" if claim["evidence_id"] in check["missing"] else "✓"
        lines.append(f"- {mark} {claim['statement']} (`{claim['evidence_id']}`)")

    action = rca["action"]
    lines += ["", "## Action"]
    if action["tool"] == "none":
        lines.append("No automatic action recommended.")
    else:
        lines.append(f"Suggested: `{action['tool']}` on `{action['service']}`: {action['reason']}")
        if not check["verified"]:
            lines.append("Not offered for approval, because the RCA is not verified.")
        elif state.get("approved"):
            lines.append(f"Approved by a human. Result: {state.get('action_result', '')}")
        else:
            lines.append("Rejected by a human. No action taken.")
    lines += ["", f"_Budget used: {usage['tool_calls']} tool calls, "
                  f"{usage['write_actions']} write actions, {usage['seconds']} s_"]
    return "\n".join(lines)


# ---------- the graph ----------

def build_graph(tools: MCPTools, budget: Budget):
    llm = get_llm()
    investigator_llm = llm.bind_tools(tools.specs_for(READ_TOOLS))
    concluder_llm = llm.with_structured_output(RCA)

    async def run_tool(name: str, args: dict) -> tuple[str, list[str], list[str]]:
        budget.charge(name, args)
        result = await tools.call(name, args)
        return result, evidence_ids(result), rollback_ids(result)

    async def plan(state: State):
        alert = state["alert"]
        topology, ev1, rb1 = await run_tool("get_service_topology", {"service": alert["service"]})
        similar, ev2, rb2 = await run_tool("find_similar_incidents",
                                           {"description": alert["summary"], "k": 3})
        context = (f"ALERT: {json.dumps(alert)}\n\n"
                   f"DEPENDENCY GRAPH:\n{topology}\n\n"
                   f"SIMILAR PAST INCIDENTS:\n{similar}")
        reply = await llm.ainvoke([SystemMessage(prompts.PLANNER), HumanMessage(context)])
        start = HumanMessage(f"{context}\n\nINVESTIGATION PLAN:\n{reply.content}\n\n"
                             "Start the investigation.")
        return {"plan": reply.content, "messages": [start],
                "evidence": ev1 + ev2, "rollbacks": rb1 + rb2}

    async def investigator(state: State):
        reply = await investigator_llm.ainvoke(
            [SystemMessage(prompts.INVESTIGATOR)] + state["messages"])
        return {"messages": [reply]}

    async def run_tools(state: State):
        results, evidence, rollbacks, exhausted = [], [], [], False
        for call in state["messages"][-1].tool_calls:
            if exhausted:
                content = "Skipped: investigation budget used up."
            elif call["name"] not in READ_TOOLS:
                content = f"ERROR: tool {call['name']} is not available during investigation."
            else:
                try:
                    content, ids, rbs = await run_tool(call["name"], call["args"])
                    evidence += ids
                    rollbacks += rbs
                except BudgetExceeded as error:
                    exhausted = True
                    content = f"BUDGET EXHAUSTED ({error}). Stop and summarise your findings."
            results.append(ToolMessage(content=content, tool_call_id=call["id"], name=call["name"]))
        return {"messages": results, "evidence": evidence, "rollbacks": rollbacks,
                "budget_exhausted": exhausted}

    async def conclude(state: State):
        transcript = render_transcript(state["messages"])
        rca = (await concluder_llm.ainvoke([SystemMessage(prompts.CONCLUDER),
                                            HumanMessage(transcript)])).model_dump()
        # An investigation cut short by the budget cannot be highly confident.
        if state.get("budget_exhausted") and rca["confidence"] == "high":
            rca["confidence"] = "medium"
        return {"rca": rca}

    def verify(state: State):
        rca = state["rca"]
        seen = set(state.get("evidence", []))
        rollbacks = set(state.get("rollbacks", []))
        cited = [c["evidence_id"] for c in rca["claims"]]
        missing = [e for e in cited if e not in seen]
        real_deploys = [e for e in cited if e.startswith("deploy:") and e not in rollbacks]

        problems = []
        if not cited:
            problems.append("The conclusion cited no evidence.")
        if missing:
            problems.append(f"These evidence IDs are not in any tool result: {missing}.")
        if rca["cause_type"] == "bad_deploy" and not real_deploys:
            problems.append("The cause is bad_deploy but no deploy evidence was cited "
                            "(a rollback is a fix, not a bad deploy). Check get_recent_deploys.")

        verified = not problems
        retries = state.get("retries", 0)
        retry = not verified and retries < MAX_RETRIES and not state.get("budget_exhausted")

        update = {"verification": {"verified": verified, "cited": cited, "missing": missing,
                                   "problems": problems, "retry": retry}}
        if retry:
            update["messages"] = [HumanMessage(
                "Verification failed. " + " ".join(problems) +
                " Investigate further or correct your findings, "
                "citing only evidence IDs that the tools returned.")]
            update["retries"] = retries + 1
        return update

    async def propose(state: State):
        """Dry-run the suggested fix so the human sees exactly what would happen."""
        action = state["rca"]["action"]
        args = {"service": action["service"]}
        preview = await tools.call(action["tool"], args)  # confirm is False, so nothing changes
        return {"proposal": {"tool": action["tool"], "args": args,
                             "reason": action["reason"], "preview": preview}}

    def approve(state: State):
        """Pause the graph and wait for a human yes/no."""
        answer = interrupt(state["proposal"])
        return {"approved": bool(answer)}

    async def act(state: State):
        """Run the approved fix for real."""
        if budget.write_actions >= budget.max_write_actions:
            return {"action_result": "Refused: the write-action limit for this incident is used up."}
        budget.write_actions += 1
        proposal = state["proposal"]
        result = await tools.call(proposal["tool"], {**proposal["args"], "confirm": True})
        return {"action_result": result}

    def report(state: State):
        return {"report": render_report(state, budget.summary())}

    def after_verify(state: State) -> str:
        if state["verification"]["retry"]:
            return "investigator"
        if state["verification"]["verified"] and state["rca"]["action"]["tool"] != "none":
            return "propose"
        return "report"

    graph = StateGraph(State)
    for name, node in [("plan", plan), ("investigator", investigator), ("tools", run_tools),
                       ("conclude", conclude), ("verify", verify), ("propose", propose),
                       ("approve", approve), ("act", act), ("report", report)]:
        graph.add_node(name, node)

    graph.add_edge(START, "plan")
    graph.add_edge("plan", "investigator")
    graph.add_conditional_edges(
        "investigator",
        lambda s: "tools" if s["messages"][-1].tool_calls else "conclude",
        ["tools", "conclude"])
    graph.add_conditional_edges(
        "tools",
        lambda s: "conclude" if s.get("budget_exhausted") else "investigator",
        ["conclude", "investigator"])
    graph.add_edge("conclude", "verify")
    graph.add_conditional_edges("verify", after_verify, ["investigator", "propose", "report"])
    graph.add_edge("propose", "approve")
    graph.add_conditional_edges(
        "approve",
        lambda s: "act" if s["approved"] else "report",
        ["act", "report"])
    graph.add_edge("act", "report")
    graph.add_edge("report", END)
    return graph.compile(checkpointer=InMemorySaver())