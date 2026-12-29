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

import httpx
import redis.asyncio as aioredis
from fastapi import FastAPI, HTTPException
from langgraph.types import Command
from pydantic import BaseModel

import config
from agent import tracing
from agent.graph import build_graph
from agent.mcp_client import connect
from guardrails import Budget

CFG = config.load()

# The agent keeps its own Redis, separate from the shop's Redis that chaos tests can stop.
REDIS_URL = os.getenv("AGENT_REDIS_URL", "redis://localhost:6380/0")
ALERTMANAGER_URL = os.getenv("ALERTMANAGER_URL", CFG["alertmanager_url"])

DEDUP_SECONDS = 900          # do not investigate the same alert on the same service twice in 15 min
COOLDOWN_SECONDS = 300       # after a fix, hold new alerts for 5 min (a fix causes a short blip)
APPROVAL_TIMEOUT = int(os.getenv("APPROVAL_TIMEOUT_SECONDS", "600"))  # auto-reject after 10 min
QUEUE_MAX_AGE = 900          # queued alerts older than 15 min are dropped
OPEN_PROBLEM_SECONDS = 900   # remember an unresolved root cause for 15 min
QUEUE_KEY = "alert_queue"
COOLDOWN_KEY = "cooldown"

SERVICE_ORDER = CFG["alert_order"]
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


async def get_status(r, incident_id: str) -> str | None:
    raw = await r.hget(f"incident:{incident_id}", "status")
    return json.loads(raw) if raw else None


async def queue_alerts(r, candidates: list[tuple[str, str]]):
    for name, service in candidates:
        await r.rpush(QUEUE_KEY, json.dumps({"alertname": name, "service": service,
                                             "queued_at": time.time()}))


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


async def active_alerts() -> list[dict] | None:
    """Alerts currently active in Alertmanager, or None if it cannot be reached."""
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(f"{ALERTMANAGER_URL}/api/v2/alerts")
            response.raise_for_status()
            return response.json()
    except httpx.HTTPError:
        return None


async def still_firing(alertname: str, service: str) -> bool:
    """Is this alert still active? If Alertmanager cannot be reached, assume yes."""
    alerts = await active_alerts()
    if alerts is None:
        return True  # better to investigate than to miss a real problem
    return any(a.get("labels", {}).get("alertname") == alertname
               and a.get("labels", {}).get("service") == service for a in alerts)


async def root_still_alerting(root: str) -> bool:
    """Is any alert still firing on the root-cause service itself?"""
    alerts = await active_alerts()
    if alerts is None:
        return True  # cannot check: keep the grouping
    return any(a.get("labels", {}).get("service") == root for a in alerts)


# ---------- grouping alerts under an open problem ----------

async def remember_open_problem(app: FastAPI, incident_id: str):
    """After an incident ends, remember its root cause if a fix was needed but not applied,
    so alerts caused by the same problem join this incident instead of starting new ones."""
    r = app.state.redis
    incident = await load(r, incident_id)
    rca, check = incident.get("rca"), incident.get("verification") or {}
    if not rca or not check.get("verified") or rca.get("cause_type") == "unknown":
        return  # only trust verified conclusions
    if (rca.get("action") or {}).get("tool", "none") == "none":
        return  # nothing needed fixing, so there is no open problem to group alerts under
    root = rca["root_cause_service"]
    if incident.get("approved"):
        await r.delete(f"open:{root}")  # the fix ran, so the problem is closed
        return
    try:
        dependents = json.loads(await app.state.tools.call(
            "get_service_topology", {"service": root})).get("dependents", [])
    except (json.JSONDecodeError, AttributeError):
        dependents = []
    await r.set(f"open:{root}", json.dumps({"incident_id": incident_id, "dependents": dependents}),
                ex=OPEN_PROBLEM_SECONDS)
    await add_event(r, incident_id, f"Problem on {root} is still open; related alerts will be attached here")


async def forget_seen_alerts(r):
    """Once a problem is fixed, a repeat of the same alert is a new problem, not a duplicate."""
    async for key in r.scan_iter("seen:*"):
        await r.delete(key)


async def attach_to_open_problem(r, alertname: str, service: str) -> str | None:
    """If this alert is explained by an open problem, attach it and return that incident's id.
    A problem that was fixed outside IncidentIQ (no alert left on its root service) is closed."""
    async for key in r.scan_iter("open:*"):
        raw = await r.get(key)
        if not raw:
            continue
        problem, root = json.loads(raw), key.split(":", 1)[1]
        if service != root and service not in problem["dependents"]:
            continue
        if not await root_still_alerting(root):
            await r.delete(key)
            await forget_seen_alerts(r)
            await add_event(r, problem["incident_id"], f"Problem on {root} has cleared")
            continue
        await add_event(r, problem["incident_id"],
                        f"Related alert attached: {alertname} on {service} (caused by {root})")
        return problem["incident_id"]
    return None


# ---------- running the agent ----------

async def run_graph(app: FastAPI, incident_id: str, inputs):
    """Run (or resume) an incident's graph until it finishes or pauses for approval."""
    r = app.state.redis
    graph = graphs[incident_id]
    alert = json.loads(await r.hget(f"incident:{incident_id}", "alert"))
    step = "after approval" if isinstance(inputs, Command) else "investigation"
    config_ = {"configurable": {"thread_id": incident_id}, "recursion_limit": 60,
               **tracing.run_config(incident_id, alert, step)}  # empty without Langfuse keys
    try:
        async for chunk in graph.astream(inputs, config=config_, stream_mode="updates"):
            for node, update in chunk.items():
                if node == "__interrupt__":
                    await save(r, incident_id, status="awaiting_approval", proposal=update[0].value)
                    await add_event(r, incident_id, "Waiting for human approval")
                    spawn(approval_timeout(app, incident_id))
                    await asyncio.to_thread(tracing.flush)
                    return  # the graph stays in memory until someone approves, rejects or it times out
                update = update or {}
                for text in describe(node, update):
                    await add_event(r, incident_id, text)
                if node == "plan":
                    await save(r, incident_id, plan=update["plan"])
                elif node == "conclude":
                    await save(r, incident_id, rca=update["rca"])
                elif node == "verify":
                    await save(r, incident_id, verification=update["verification"])
                elif node == "act":
                    # A fix restarts a container, which causes a short burst of errors.
                    await r.set(COOLDOWN_KEY, incident_id, ex=COOLDOWN_SECONDS)
                    await forget_seen_alerts(r)  # after the cooldown, a repeat is a new problem
                    spawn(check_queue_after_cooldown(app))
                elif node == "report":
                    await save(r, incident_id, status="completed", report=update["report"],
                               finished_at=now())
                    await remember_open_problem(app, incident_id)
    except Exception as error:  # keep the server alive and record what went wrong
        await save(r, incident_id, status="failed", error=repr(error), finished_at=now())
        await add_event(r, incident_id, f"Failed: {error!r}")
    await asyncio.to_thread(tracing.flush)  # send this run's trace to Langfuse now
    graphs.pop(incident_id, None)
    await process_queue(app)  # this incident is done: look at alerts that arrived meanwhile


async def resume(app: FastAPI, incident_id: str, approved: bool, note: str):
    r = app.state.redis
    await save(r, incident_id, status="investigating", approved=approved)
    await add_event(r, incident_id, note)
    spawn(run_graph(app, incident_id, Command(resume=approved)))


async def approval_timeout(app: FastAPI, incident_id: str):
    """If nobody answers in time, reject the fix so the incident does not block others."""
    await asyncio.sleep(APPROVAL_TIMEOUT)
    if incident_id in graphs and await get_status(app.state.redis, incident_id) == "awaiting_approval":
        await resume(app, incident_id, False,
                     f"No answer in {APPROVAL_TIMEOUT // 60} minutes, rejected automatically")


async def check_queue_after_cooldown(app: FastAPI, delay: float = COOLDOWN_SECONDS + 5):
    """Alerts that arrived during the cooldown are held, not dropped: look at them once it ends.
    A blip from the fix has cleared by then; an alert that is still firing is a real new problem."""
    await asyncio.sleep(delay)
    await process_queue(app)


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


async def process_queue(app: FastAPI):
    """Start the next queued alert that still needs an investigation."""
    r = app.state.redis
    while not graphs:
        if await r.exists(COOLDOWN_KEY):
            return  # keep the queue; check_queue_after_cooldown looks again when it ends
        raw = await r.lpop(QUEUE_KEY)
        if raw is None:
            return
        item = json.loads(raw)
        name, service = item["alertname"], item["service"]
        if time.time() - item["queued_at"] > QUEUE_MAX_AGE:
            reason = "too old"
        elif not await still_firing(name, service):
            reason = "no longer firing"
        elif related := await attach_to_open_problem(r, name, service):
            reason = f"attached to open incident {related}"
        elif not await r.set(f"seen:{name}:{service}", 1, nx=True, ex=DEDUP_SECONDS):
            reason = "investigated recently"
        else:
            print(f"[queue] starting queued alert {name} on {service}")
            await start_incident(app, name, service)
            return
        print(f"[queue] skipped {name} on {service}: {reason}")


# ---------- server setup ----------

@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.redis = r = aioredis.from_url(REDIS_URL, decode_responses=True)
    # Incidents left unfinished by a previous run can never resume (their graphs lived in memory).
    for incident_id in await r.zrange("incidents", 0, -1):
        if await get_status(r, incident_id) in ("investigating", "awaiting_approval"):
            await save(r, incident_id, status="abandoned", finished_at=now())
            await add_event(r, incident_id, "Server restarted before this incident finished")
    await r.delete(QUEUE_KEY)

    async with connect() as tools:
        print("Warming up models (only once, at startup)...")
        await tools.call("find_similar_incidents", {"description": "warm up", "k": 1})
        await tools.call("query_logs", {"service": "payment", "limit": 1})
        app.state.tools = tools
        ttl = await r.ttl(COOLDOWN_KEY)
        if ttl > 0:  # a cooldown from before a restart: still check the queue when it ends
            spawn(check_queue_after_cooldown(app, ttl + 5))
        print("IncidentIQ is ready for alerts")
        yield
    await r.aclose()


app = FastAPI(title="IncidentIQ", lifespan=lifespan)


class Decision(BaseModel):
    approved: bool


class ManualAlert(BaseModel):
    alertname: str = "HighLatency"
    service: str = "gateway"


@app.post("/alerts")
async def receive_alerts(payload: dict):
    """Alertmanager webhook: investigate one firing alert, or queue it if busy or cooling down."""
    r = app.state.redis
    candidates = []
    for alert in payload.get("alerts", []):
        labels = alert.get("labels", {})
        name, service = labels.get("alertname"), labels.get("service")
        if alert.get("status") == "firing" and name in SUMMARIES and service:
            candidates.append((name, service))
    if not candidates:
        return {"started": None, "reason": "no firing alerts that IncidentIQ handles"}

    # One problem often fires alerts on several services; start from the one closest to users,
    # because the agent follows dependencies downward from there.
    candidates.sort(key=lambda c: SERVICE_ORDER.index(c[1]) if c[1] in SERVICE_ORDER else 99)

    if await r.exists(COOLDOWN_KEY):  # a fix was just applied: hold the alerts, check them later
        await queue_alerts(r, candidates)
        return {"started": None, "queued": len(candidates),
                "reason": "cooldown after a fix: these alerts are checked again when it ends"}

    if graphs:  # busy: keep the alerts and look at them when the current incident ends
        await queue_alerts(r, candidates)
        return {"started": None, "queued": len(candidates),
                "reason": f"incident {next(iter(graphs))} is in progress"}

    attached = []
    for name, service in candidates:
        if related := await attach_to_open_problem(r, name, service):
            attached.append(related)
            continue
        if await r.set(f"seen:{name}:{service}", 1, nx=True, ex=DEDUP_SECONDS):
            return {"started": await start_incident(app, name, service)}
    if attached:
        return {"started": None, "reason": f"attached to open incident {attached[0]}"}
    return {"started": None, "reason": "these alerts were investigated recently"}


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
    if incident_id not in graphs or await get_status(app.state.redis, incident_id) != "awaiting_approval":
        raise HTTPException(409, "This incident is not waiting for approval")
    await resume(app, incident_id, decision.approved,
                 "Approved by a human" if decision.approved else "Rejected by a human")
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