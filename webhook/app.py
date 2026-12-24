"""IncidentIQ webhook server: Alertmanager sends alerts here and the agent investigates them.
Every incident and every step is saved in Redis, so a dashboard can show them.

Run: uvicorn webhook.app:app --port 8080
"""
import asyncio
import json
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import redis.asyncio as aioredis
from fastapi import FastAPI, HTTPException
from langgraph.types import Command
from pydantic import BaseModel

from agent.graph import build_graph
from agent.mcp_client import connect
from guardrails import Budget

# The agent keeps its own Redis, separate from the shop's Redis that chaos tests can stop.
REDIS_URL = os.getenv("AGENT_REDIS_URL", "redis://localhost:6380/0")
DEDUP_SECONDS = 900  # do not investigate the same alert on the same service twice in 15 minutes
SERVICE_ORDER = ["gateway", "orders", "payment", "inventory", "notification", "redis"]
SUMMARIES = {
    "HighLatency": "p95 latency of {s} is above 1 second",
    "HighErrorRate": "more than 5% of requests to {s} fail with 5xx errors",
    "ServiceDown": "{s} is down and not reachable",
}

graphs: dict = {}            # incident id -> its graph, kept while it runs or waits for approval
tasks: set[asyncio.Task] = set()


# ---------- helpers ----------

def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def spawn(coro):
    """Run work in the background and keep a reference so it is not garbage-collected."""
    task = asyncio.create_task(coro)
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def save(r, incident_id: str, **fields):
    await r.hset(f"incident:{incident_id}", mapping={k: json.dumps(v) for k, v in fields.items()})


async def add_event(r, incident_id: str, text: str):
    print(f"[{incident_id}] {text}")
    await r.rpush(f"incident:{incident_id}:events", json.dumps({"ts": now(), "text": text}))


async def load(r, incident_id: str) -> dict:
    raw = await r.hgetall(f"incident:{incident_id}")
    if not raw:
        raise HTTPException(404, f"Incident {incident_id} not found")
    data = {k: json.loads(v) for k, v in raw.items()}
    data["events"] = [json.loads(e) for e in await r.lrange(f"incident:{incident_id}:events", 0, -1)]
    return data


def describe(node: str, update: dict) -> list[str]:
    """Short human-readable lines for one step of the graph."""
    if node == "plan":
        return ["Plan ready"]
    if node == "investigator":
        message = update["messages"][-1]
        if message.tool_calls:
            return [f"Calling {c['name']}({json.dumps(c['args'])})" for c in message.tool_calls]
        return ["Investigation finished"]
    if node == "tools":
        return [f"Result: {m.content[:150]}" for m in update["messages"]]
    if node == "conclude":
        rca = update["rca"]
        return [f"Root cause: {rca['root_cause_service']} ({rca['cause_type']}), "
                f"confidence {rca['confidence']}"]
    if node == "verify":
        v = update["verification"]
        if v["verified"]:
            return ["Evidence verified"]
        prefix = "Verification failed, investigating again: " if v["retry"] else "Verification failed: "
        return [prefix + " ".join(v["problems"])]
    if node == "propose":
        p = update["proposal"]
        return [f"Proposed fix: {p['tool']} on {p['args']['service']}"]
    if node == "act":
        return [f"Action result: {update['action_result']}"]
    if node == "report":
        return ["Report ready"]
    return []


# ---------- running the agent ----------

async def run_graph(app: FastAPI, incident_id: str, inputs):
    """Run (or resume) an incident's graph until it finishes or pauses for approval."""
    r = app.state.redis
    graph = graphs[incident_id]
    config = {"configurable": {"thread_id": incident_id}, "recursion_limit": 60}
    try:
        async for chunk in graph.astream(inputs, config=config, stream_mode="updates"):
            for node, update in chunk.items():
                if node == "__interrupt__":
                    await save(r, incident_id, status="awaiting_approval", proposal=update[0].value)
                    await add_event(r, incident_id, "Waiting for human approval")
                    return  # the graph stays in memory until someone approves or rejects
                update = update or {}
                for text in describe(node, update):
                    await add_event(r, incident_id, text)
                if node == "plan":
                    await save(r, incident_id, plan=update["plan"])
                elif node == "conclude":
                    await save(r, incident_id, rca=update["rca"])
                elif node == "report":
                    await save(r, incident_id, status="completed", report=update["report"],
                               finished_at=now())
    except Exception as error:  # keep the server alive and record what went wrong
        await save(r, incident_id, status="failed", error=repr(error), finished_at=now())
        await add_event(r, incident_id, f"Failed: {error!r}")
    graphs.pop(incident_id, None)


async def start_incident(app: FastAPI, alertname: str, service: str) -> str:
    r = app.state.redis
    incident_id = f"IQ-{datetime.now():%m%d-%H%M%S}-{uuid.uuid4().hex[:4]}"
    alert = {"alertname": alertname, "service": service,
             "summary": SUMMARIES[alertname].format(s=service)}
    graphs[incident_id] = build_graph(app.state.tools, Budget())
    await save(r, incident_id, id=incident_id, status="investigating", alert=alert, started_at=now())
    await r.zadd("incidents", {incident_id: time.time()})
    await add_event(r, incident_id, f"Alert received: {alert['summary']}")
    spawn(run_graph(app, incident_id, {"alert": alert, "retries": 0}))
    return incident_id


# ---------- server setup ----------

@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.redis = aioredis.from_url(REDIS_URL, decode_responses=True)
    async with connect() as tools:
        print("Warming up models (only once, at startup)...")
        await tools.call("find_similar_incidents", {"description": "warm up", "k": 1})
        await tools.call("query_logs", {"service": "payment", "limit": 1})
        app.state.tools = tools
        print("IncidentIQ is ready for alerts")
        yield
    await app.state.redis.aclose()


app = FastAPI(title="IncidentIQ", lifespan=lifespan)


class Decision(BaseModel):
    approved: bool


class ManualAlert(BaseModel):
    alertname: str = "HighLatency"
    service: str = "gateway"


@app.post("/alerts")
async def receive_alerts(payload: dict):
    """Alertmanager webhook: start one investigation for a group of firing alerts."""
    candidates = []
    for alert in payload.get("alerts", []):
        labels = alert.get("labels", {})
        name, service = labels.get("alertname"), labels.get("service")
        if alert.get("status") == "firing" and name in SUMMARIES and service:
            candidates.append((name, service))
    if not candidates:
        return {"started": None, "reason": "no firing alerts that IncidentIQ handles"}
    if graphs:
        return {"started": None, "reason": f"incident {next(iter(graphs))} is already in progress"}

    # One problem often fires alerts on several services; start from the one closest to users,
    # because the agent follows dependencies downward from there.
    candidates.sort(key=lambda c: SERVICE_ORDER.index(c[1]) if c[1] in SERVICE_ORDER else 99)
    name, service = candidates[0]
    if not await app.state.redis.set(f"seen:{name}:{service}", 1, nx=True, ex=DEDUP_SECONDS):
        return {"started": None, "reason": f"{name} on {service} was investigated recently"}
    return {"started": await start_incident(app, name, service)}


@app.post("/investigate")
async def investigate(alert: ManualAlert):
    """Start an investigation by hand (for testing and the dashboard)."""
    if alert.alertname not in SUMMARIES:
        raise HTTPException(400, f"alertname must be one of {list(SUMMARIES)}")
    if graphs:
        raise HTTPException(409, f"Incident {next(iter(graphs))} is already in progress")
    return {"started": await start_incident(app, alert.alertname, alert.service)}


@app.post("/incidents/{incident_id}/approve")
async def approve(incident_id: str, decision: Decision):
    r = app.state.redis
    incident = await load(r, incident_id)
    if incident["status"] != "awaiting_approval" or incident_id not in graphs:
        raise HTTPException(409, "This incident is not waiting for approval")
    await save(r, incident_id, status="investigating", approved=decision.approved)
    await add_event(r, incident_id, "Approved by a human" if decision.approved else "Rejected by a human")
    spawn(run_graph(app, incident_id, Command(resume=decision.approved)))
    return {"ok": True}


@app.get("/incidents")
async def list_incidents(limit: int = 20):
    r = app.state.redis
    ids = await r.zrevrange("incidents", 0, limit - 1)
    result = []
    for incident_id in ids:
        data = await load(r, incident_id)
        result.append({k: data.get(k) for k in ("id", "status", "alert", "started_at", "finished_at")})
    return result


@app.get("/incidents/{incident_id}")
async def get_incident(incident_id: str):
    return await load(app.state.redis, incident_id)