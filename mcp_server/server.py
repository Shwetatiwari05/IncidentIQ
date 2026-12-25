"""IncidentIQ MCP server: the tools the agent uses to investigate incidents.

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
from graph import retrieval  # noqa: E402

import guardrails  # noqa: E402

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


LOG_DIR = ROOT / "logs"
DEPLOYS_FILE = ROOT / "data" / "deploys.jsonl"
PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://localhost:9090")

APP_SERVICES = ["gateway", "orders", "payment", "inventory", "notification"]
ALL_SERVICES = APP_SERVICES + ["redis", "sqlite"]
VERSION_VAR = {  # services that have versions and can be rolled back
    "payment": "PAYMENT_VERSION",
    "orders": "ORDERS_VERSION",
    "notification": "NOTIFICATION_VERSION",
}
RESTARTABLE = APP_SERVICES + ["redis"]

METRIC_QUERIES = {
    "p95_latency": (
        'histogram_quantile(0.95, sum by (le) '
        '(rate(http_request_duration_seconds_bucket{{service="{s}"}}[{w}])))', "seconds"),
    "error_rate": (
        'sum(rate(http_requests_total{{service="{s}",status=~"5.."}}[{w}])) '
        '/ sum(rate(http_requests_total{{service="{s}"}}[{w}]))', "ratio (0-1)"),
    "request_rate": (
        'sum(rate(http_requests_total{{service="{s}"}}[{w}]))', "requests per second"),
    "cache_hit_rate": (
        'sum(rate(cache_requests_total{{service="{s}",result="hit"}}[{w}])) '
        '/ sum(rate(cache_requests_total{{service="{s}"}}[{w}]))', "ratio (0-1)"),
    "up": ('max(up{{service="{s}"}})', "1 = reachable, 0 = down"),
}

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
    for d in deploys:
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


@mcp.tool()
def query_logs(service: str, level: str | None = None, minutes: int = 15,
               contains: str | None = None, limit: int = 30) -> list[dict]:
    """Return recent log lines of an app service, newest first.
    Optional filters: level (INFO, WARN, ERROR), time window in minutes, and text it must contain."""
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
    return apply_guardrails(results)


@mcp.tool()
def get_metrics(service: str, metric: str, minutes: int = 5) -> dict:
    """Get the current value of a metric for an app service from Prometheus.
    metric: p95_latency, error_rate, request_rate, cache_hit_rate (inventory only) or up."""
    check_service(service, APP_SERVICES)
    if metric not in METRIC_QUERIES:
        raise ValueError(f"Unknown metric '{metric}'. Valid options: {', '.join(METRIC_QUERIES)}")
    minutes = max(1, min(minutes, 60))

    template, unit = METRIC_QUERIES[metric]
    promql = template.format(s=service, w=f"{minutes}m")
    response = httpx.get(f"{PROMETHEUS_URL}/api/v1/query", params={"query": promql}, timeout=5)
    response.raise_for_status()
    result = response.json()["data"]["result"]

    value = None
    if result:
        raw = float(result[0]["value"][1])
        value = None if raw != raw else round(raw, 4)  # NaN means no traffic in the window
    return {"service": service, "metric": metric, "window_minutes": minutes,
            "value": value, "unit": unit, "evidence_id": f"metric:{service}:{metric}"}


# ---------- write tools (need human approval) ----------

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