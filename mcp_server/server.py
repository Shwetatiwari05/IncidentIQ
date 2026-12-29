"""IncidentIQ MCP server: the tools the agent uses to investigate incidents.
Everything about the watched system comes from the system file (see config.py).

Run: python mcp_server/server.py   (stdio transport)
"""
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from mcp.server.fastmcp import FastMCP

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import config  # noqa: E402
import guardrails  # noqa: E402
from graph import retrieval  # noqa: E402

CFG = config.load()

SAFE_FIELDS = {"ts", "service", "level", "request_id", "version", "evidence_id", "path"}
BLOCKED_TEXT = "[removed by guardrail: possible prompt injection]"


def apply_guardrails(entries: list[dict]) -> list[dict]:
    """Redact PII in log entries, then hide lines that look like prompt injection."""
    for entry in entries:
        for key, value in list(entry.items()):
            if isinstance(value, str) and key not in SAFE_FIELDS:
                clean, found = guardrails.redact(value)
                if found:
                    entry[key] = clean
                    entry.setdefault("guardrails", []).append("pii_redacted")

    texts = [" ".join(str(v) for k, v in e.items() if k not in SAFE_FIELDS) for e in entries]
    for entry, flagged in zip(entries, guardrails.is_injection(texts)):
        if flagged:
            for key, value in list(entry.items()):
                if isinstance(value, str) and key not in SAFE_FIELDS:
                    entry[key] = BLOCKED_TEXT
            entry.setdefault("guardrails", []).append("injection_blocked")
    return entries


# ---------- system details (from the system file) ----------

LOG_DIR = ROOT / CFG["logs"]["dir"]
DEPLOYS_FILE = ROOT / CFG["deploys_file"]
PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", CFG["prometheus_url"])

APP_SERVICES = CFG["app_services"]
ALL_SERVICES = list(CFG["services"])
VERSION_VAR = CFG["actions"].get("rollback", {})   # services that can be rolled back
RESTARTABLE = CFG["actions"].get("restart", [])
METRICS = CFG["metrics"]
METRIC_LIST = ", ".join(f"{name} ({m['note']})" if m.get("note") else name
                        for name, m in METRICS.items())
NO_METRICS = ", ".join(s for s in ALL_SERVICES if s not in APP_SERVICES) or "none"

mcp = FastMCP("incidentiq")


def check_service(service: str, allowed: list[str]):
    if service not in allowed:
        raise ValueError(f"Unknown service '{service}'. Valid options: {', '.join(allowed)}")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


# ---------- reading logs from the end ----------

def read_backwards(path: Path, chunk_size: int = 65536):
    """Yield (byte_offset, line) from the end of a file towards the start,
    reading it in small chunks so a large file is never loaded whole."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        pos = f.tell()
        tail = b""
        while pos > 0:
            step = min(chunk_size, pos)
            pos -= step
            f.seek(pos)
            lines = (f.read(step) + tail).split(b"\n")
            tail = lines.pop(0)  # may be cut in the middle; finished with the next chunk
            starts, cursor = [], pos + len(tail) + 1
            for line in lines:
                starts.append(cursor)
                cursor += len(line) + 1
            for start, line in zip(reversed(starts), reversed(lines)):
                if line.strip():
                    yield start, line.decode("utf-8", errors="replace")
        if tail.strip():
            yield 0, tail.decode("utf-8", errors="replace")


def recent_log_lines(service: str):
    """Log lines of a service, newest first: the current file, then the rotated one."""
    for name, tag in ((f"{service}.log", service), (f"{service}.log.1", f"{service}.1")):
        path = LOG_DIR / name
        if path.exists():
            for offset, line in read_backwards(path):
                yield f"log:{tag}:{offset}", line


# ---------- read tools ----------

@mcp.tool()
def get_service_topology(service: str) -> dict:
    """Return the dependency paths of a service (what it calls, up to 3 hops)
    and the services that depend on it."""
    check_service(service, ALL_SERVICES)
    result = retrieval.get_service_topology(service)
    result["evidence_id"] = f"topology:{service}"
    return result


@mcp.tool()
def get_recent_deploys(service: str, minutes: int = 60) -> list[dict]:
    """List deployments in the last N minutes on this service or on any service it depends on."""
    check_service(service, ALL_SERVICES)
    minutes = max(1, min(minutes, 1440))
    deploys = retrieval.get_recent_deploys(service, minutes)
    if not deploys:  # "nothing was deployed" is evidence too, so it gets an ID the agent can cite
        return [{"result": f"no deploys in the last {minutes} minutes on {service} "
                           "or the services it depends on",
                 "evidence_id": f"deploys:{service}:none"}]
    latest = {}  # the newest deploy of each service is the one running now
    for d in deploys:
        if d["service"] not in latest or d["ts"] > latest[d["service"]]["ts"]:
            latest[d["service"]] = d
    for d in deploys:
        d["live"] = d is latest[d["service"]]  # False: already replaced, e.g. rolled back
        d["evidence_id"] = f'deploy:{d["service"]}:{d["version"]}'
    return deploys


@mcp.tool()
def find_similar_incidents(description: str, k: int = 3) -> list[dict]:
    """Find past incidents similar to a description, with their root cause
    and the runbook that resolved them."""
    k = max(1, min(k, 5))
    incidents = retrieval.find_similar_incidents(description, k)
    for inc in incidents:
        inc["evidence_id"] = f'incident:{inc["id"]}'
    return incidents


@mcp.tool(description=f"Return recent log lines of an app service ({', '.join(APP_SERVICES)}), "
                      "newest first. Optional filters: level (INFO, WARN, ERROR), time window "
                      "in minutes, and text the line must contain.")
def query_logs(service: str, level: str | None = None, minutes: int = 15,
               contains: str | None = None, limit: int = 30) -> list[dict]:
    check_service(service, APP_SERVICES)
    minutes = max(1, min(minutes, 120))
    limit = max(1, min(limit, 50))
    since = datetime.now(timezone.utc) - timedelta(minutes=minutes)

    results = []
    for evidence_id, line in recent_log_lines(service):
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "ts" not in entry:
            continue
        if datetime.fromisoformat(entry["ts"]) < since:
            break  # everything further back is older still
        if level and entry.get("level") != level.upper():
            continue
        if contains and contains.lower() not in json.dumps(entry).lower():
            continue
        entry["evidence_id"] = evidence_id
        results.append(entry)
        if len(results) >= limit:
            break
    if not results:  # "no matching lines" is evidence too, so it gets an ID the agent can cite
        tag = (level or "any").upper()
        return [{"result": f"no {tag} log lines in the last {minutes} minutes",
                 "service": service, "evidence_id": f"logs:{service}:{tag}:none"}]
    return apply_guardrails(results)


@mcp.tool(description=f"Get the current value of a metric for an app service "
                      f"({', '.join(APP_SERVICES)}) from Prometheus. metric: one of {METRIC_LIST}. "
                      f"These have no metrics: {NO_METRICS}; check the services that call them instead.")
def get_metrics(service: str, metric: str, minutes: int = 5) -> dict:
    check_service(service, APP_SERVICES)
    if metric not in METRICS:
        raise ValueError(f"Unknown metric '{metric}'. Valid options: {', '.join(METRICS)}")
    minutes = max(1, min(minutes, 60))

    promql = METRICS[metric]["query"].replace("$service", service).replace("$window", f"{minutes}m")
    response = httpx.get(f"{PROMETHEUS_URL}/api/v1/query", params={"query": promql}, timeout=5)
    response.raise_for_status()
    result = response.json()["data"]["result"]

    value = None
    if result:
        raw = float(result[0]["value"][1])
        value = None if raw != raw else round(raw, 4)  # NaN means no traffic in the window
    return {"service": service, "metric": metric, "window_minutes": minutes,
            "value": value, "unit": METRICS[metric]["unit"],
            "evidence_id": f"metric:{service}:{metric}"}


# ---------- write tools (need human approval) ----------
# actions.type is checked in config.py; only docker_compose is supported for now.

@mcp.tool()
def rollback_deploy(service: str, version: str = "v1.0", confirm: bool = False) -> dict:
    """Roll a service back to an earlier version. WRITE ACTION.
    With confirm=False it only describes what would happen.
    Call with confirm=True only after a human has approved."""
    if service not in VERSION_VAR:
        raise ValueError(f"Rollback is supported for: {', '.join(VERSION_VAR)}")
    if not confirm:
        return {"status": "dry_run", "would_do": f"roll back {service} to {version}",
                "requires_approval": True}

    subprocess.run(["docker", "compose", "up", "-d", "--no-deps", service], cwd=ROOT,
                   env={**os.environ, VERSION_VAR[service]: version},
                   check=True, capture_output=True)
    with open(DEPLOYS_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": now(), "service": service, "version": version,
                            "change": "rollback by IncidentIQ"}) + "\n")
    return {"status": "rolled_back", "service": service, "version": version}


@mcp.tool()
def restart_service(service: str, confirm: bool = False) -> dict:
    """Start a stopped or crashed service container. WRITE ACTION.
    With confirm=False it only describes what would happen.
    Call with confirm=True only after a human has approved."""
    check_service(service, RESTARTABLE)
    if not confirm:
        return {"status": "dry_run", "would_do": f"start the {service} container",
                "requires_approval": True}
    subprocess.run(["docker", "start", service], check=True, capture_output=True)
    return {"status": "started", "service": service}


if __name__ == "__main__":
    mcp.run()  # stdio: the client starts this script and talks to it over stdin/stdout