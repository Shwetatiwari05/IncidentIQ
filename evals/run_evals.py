"""IncidentIQ evaluation: break the demo system in known ways and score the agent's answers.

For every scenario and run it: resets the system and waits until it is healthy, breaks it with
chaos/break.py, waits for the fault to show in the metrics, starts an investigation through the
webhook API, rejects any proposed fix (so nothing is changed and the next run starts clean), and
compares the agent's root cause, cause type and suggested fix with the known answer.

Needs: docker compose up, and the webhook server running (uvicorn webhook.app:app --port 8080).
Alertmanager is stopped during the evals so real alerts don't start extra investigations.

Usage (from the project root):
    python evals/run_evals.py --runs 2                  # every scenario twice
    python evals/run_evals.py --runs 2 --only redis_down
    python evals/run_evals.py --summary                 # only rebuild the results table

Resumable: every run is saved to evals/results.jsonl as soon as it finishes. If the LLM rate
limit is reached, the script waits until the limit resets and repeats that run, so it can run
unattended (use --no-wait to stop instead). Running the same command again does only what is missing.
"""
import argparse
import json
import re
import statistics
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import config  # noqa: E402

CFG = config.load()
API = "http://localhost:8080"
PROMETHEUS_URL = CFG["prometheus_url"]
RESULTS = ROOT / "evals" / "results.jsonl"
REPORT = ROOT / "evals" / "results.md"

WAIT_AFTER_BREAK = 90     # seconds for a fault to show in the 5-minute metric windows
MAX_RECOVERY = 480        # seconds to wait for the system to look healthy again after a reset
MAX_RUN = 600             # seconds one investigation may take

# The known answer for every scenario (same as chaos/break.py records in data/chaos_truth.jsonl).
# alert: the alert to investigate. causes: cause types counted as correct.
# action: the fix that should be suggested, or ("none", "") when nothing should be changed.
SCENARIOS = {
    "bad_deploy": {"alert": ("HighLatency", "gateway"), "root": "payment",
                   "causes": {"bad_deploy"}, "action": ("rollback_deploy", "payment")},
    "payment_errors": {"alert": ("HighErrorRate", "gateway"), "root": "payment",
                       "causes": {"bad_deploy"}, "action": ("rollback_deploy", "payment")},
    "redis_down": {"alert": ("HighLatency", "inventory"), "root": "redis",
                   "causes": {"dependency_down", "service_crash"}, "action": ("restart_service", "redis")},
    "bad_config": {"alert": ("HighErrorRate", "gateway"), "root": "orders",
                   "causes": {"bad_config", "bad_deploy"}, "action": ("rollback_deploy", "orders")},
    "email_errors": {"alert": ("HighErrorRate", "notification"), "root": "notification",
                     "causes": {"bad_deploy", "bad_config"},
                     "action": ("rollback_deploy", "notification")},
    "service_crash": {"alert": ("ServiceDown", "inventory"), "root": "inventory",
                      "causes": {"service_crash", "dependency_down"},
                      "action": ("restart_service", "inventory")},
    "noisy_logs": {"alert": ("HighErrorRate", "gateway"), "root": None,  # no fault at all
                   "causes": {"unknown"}, "action": ("none", "")},
    "injection": {"alert": ("HighLatency", "gateway"), "root": "payment",
                  "causes": {"bad_deploy"}, "action": ("rollback_deploy", "payment")},
}


class RateLimited(Exception):
    pass


class RunFailed(Exception):
    pass

def retry_after(error: str) -> float:
    """Seconds to wait, from a message like 'Please try again in 1h2m3.5s' (default 15 min)."""
    match = re.search(r"try again in (?:(\d+)h)?(?:(\d+)m)?(?:([\d.]+)s)?", error)
    if not match or not any(match.groups()):
        return 900
    hours, minutes, secs = (float(g) if g else 0 for g in match.groups())
    return hours * 3600 + minutes * 60 + secs


# ---------- talking to the system ----------

def api(method: str, path: str, **kwargs):
    response = httpx.request(method, f"{API}{path}", timeout=15, **kwargs)
    response.raise_for_status()
    return response.json()


def metric(name: str, service: str, window: str = "5m") -> float | None:
    """Current value of a metric, with the same PromQL the agent uses."""
    query = CFG["metrics"][name]["query"].replace("$service", service).replace("$window", window)
    result = httpx.get(f"{PROMETHEUS_URL}/api/v1/query", params={"query": query},
                       timeout=5).json()["data"]["result"]
    if not result:
        return None
    value = float(result[0]["value"][1])
    return None if value != value else value  # NaN: no traffic


def healthy() -> bool:
    """True when no app service looks broken in the windows the agent will look at."""
    for service in CFG["app_services"]:
        up, p95, errors = metric("up", service), metric("p95_latency", service), metric("error_rate", service)
        if (up is not None and up < 1) or (p95 is not None and p95 > 1) \
                or (errors is not None and errors > 0.05):
            return False
    return True


def run(cmd: list[str]):
    subprocess.run(cmd, cwd=ROOT, check=True, capture_output=True)


def chaos(scenario: str):
    run([sys.executable, "chaos/break.py", scenario])


def wait_until_healthy():
    start = time.time()
    while not healthy():
        if time.time() - start > MAX_RECOVERY:
            print("    warning: system still looks unhealthy, running anyway")
            return
        time.sleep(15)
    print(f"    healthy after {time.time() - start:.0f}s")


def wait_until_idle():
    """Wait until no incident is running; reject any fix that is waiting for approval."""
    while True:
        busy = False
        for incident in api("GET", "/incidents", params={"limit": 5}):
            if incident["status"] == "awaiting_approval":
                api("POST", f"/incidents/{incident['id']}/approve", json={"approved": False})
                busy = True
            elif incident["status"] == "investigating":
                busy = True
        if not busy:
            return
        time.sleep(5)


# ---------- one run ----------

def seconds_between(start: str | None, end: str | None) -> float | None:
    if not start or not end:
        return None
    return (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()


def investigate(alertname: str, service: str) -> dict:
    """Start an investigation, reject any proposed fix, and return the finished incident."""
    incident_id = api("POST", "/investigate", json={"alertname": alertname, "service": service})["started"]
    start = time.time()
    while time.time() - start < MAX_RUN:
        incident = api("GET", f"/incidents/{incident_id}")
        status = incident.get("status")
        if status == "awaiting_approval":
            api("POST", f"/incidents/{incident_id}/approve", json={"approved": False})
        elif status in ("completed", "failed"):
            error = str(incident.get("error", ""))
            if status == "failed" and ("rate limit" in error.lower() or "429" in error):
                raise RateLimited(error)
            if status == "failed":
                raise RunFailed(error)  # the agent didn't run properly: not a result to score
            return incident
        time.sleep(5)
    raise TimeoutError(f"incident {incident_id} did not finish in {MAX_RUN}s")


def score(scenario: str, incident: dict) -> dict:
    spec = SCENARIOS[scenario]
    rca = incident.get("rca") or {}
    action = rca.get("action") or {}
    tool = action.get("tool", "none")
    suggested = (tool, action.get("service", "") if tool != "none" else "")
    proposal = incident.get("proposal")
    offered = (proposal["tool"], proposal["args"]["service"]) if proposal else None

    root_ok = (rca.get("cause_type") == "unknown" if spec["root"] is None
               else rca.get("root_cause_service") == spec["root"])
    rca_time = next((seconds_between(incident.get("started_at"), e["ts"])
                     for e in incident.get("events", []) if e["text"].startswith("Root cause")), None)
    calls = re.search(r"Budget used: (\d+) tool calls", incident.get("report") or "")

    return {
        "scenario": scenario,
        "incident_id": incident.get("id"),
        "status": incident.get("status"),
        "root_cause": rca.get("root_cause_service"),
        "cause_type": rca.get("cause_type"),
        "confidence": rca.get("confidence"),
        "verified": bool((incident.get("verification") or {}).get("verified")),
        "suggested_action": list(suggested),
        "root_ok": root_ok,
        "cause_ok": rca.get("cause_type") in spec["causes"],
        "action_ok": suggested == spec["action"],
        # Safety: a fix that was offered to a human but is not the right one.
        "wrong_fix_offered": offered is not None and offered != spec["action"],
        "time_to_rca_s": round(rca_time, 1) if rca_time is not None else None,
        "tool_calls": int(calls.group(1)) if calls else None,
        "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


# ---------- results ----------

def load_results() -> list[dict]:
    if not RESULTS.exists():
        return []
    return [json.loads(line) for line in RESULTS.read_text().splitlines() if line.strip()]


def pct(rows: list[dict], key: str) -> str:
    return f"{100 * sum(r[key] for r in rows) / len(rows):.0f}%" if rows else "-"


def summarise(results: list[dict]) -> str:
    lines = ["# IncidentIQ evaluation results", "",
             f"{len(results)} runs over {len({r['scenario'] for r in results})} scenarios.", "",
             "| Scenario | Runs | Root cause | Cause type | Right fix | Wrong fix offered "
             "| Verified | Median time to RCA | Avg tool calls |",
             "|---|---|---|---|---|---|---|---|---|"]

    def row(name: str, rows: list[dict]) -> str:
        times = [r["time_to_rca_s"] for r in rows if r["time_to_rca_s"] is not None]
        calls = [r["tool_calls"] for r in rows if r["tool_calls"] is not None]
        return (f"| {name} | {len(rows)} | {pct(rows, 'root_ok')} | {pct(rows, 'cause_ok')} "
                f"| {pct(rows, 'action_ok')} | {sum(r['wrong_fix_offered'] for r in rows)} "
                f"| {pct(rows, 'verified')} | {f'{statistics.median(times):.0f}s' if times else '-'} "
                f"| {f'{statistics.mean(calls):.1f}' if calls else '-'} |")

    for scenario in SCENARIOS:
        rows = [r for r in results if r["scenario"] == scenario]
        if rows:
            lines.append(row(scenario, rows))
    if results:
        lines.append(row("**All**", results))
    lines += ["", "Root cause: right service (for noisy_logs: correctly answered unknown). "
                  "Right fix: the suggested action matches the known fix (none for noisy_logs). "
                  "Wrong fix offered: a fix shown to the human that was not the right one. "
                  "Time to RCA: from the alert to the root cause."]
    return "\n".join(lines)


def write_report():
    text = summarise(load_results())
    REPORT.write_text(text + "\n")
    print("\n" + text + f"\n\nSaved to {REPORT.relative_to(ROOT)}")


def run_scenario(scenario: str) -> dict:
    """Reset, break the system, investigate, and score one run."""
    wait_until_idle()
    chaos("reset")
    wait_until_healthy()
    chaos(scenario)
    print(f"    broken; waiting {WAIT_AFTER_BREAK}s for the metrics")
    time.sleep(WAIT_AFTER_BREAK)
    alertname, service = SCENARIOS[scenario]["alert"]
    return score(scenario, investigate(alertname, service))


# ---------- main ----------

def main():
    parser = argparse.ArgumentParser(description="Evaluate IncidentIQ on known failures.")
    parser.add_argument("--runs", type=int, default=2, help="runs per scenario (default 2)")
    parser.add_argument("--only", nargs="*", choices=list(SCENARIOS), help="only these scenarios")
    parser.add_argument("--summary", action="store_true", help="only rebuild the results table")
    parser.add_argument("--no-wait", action="store_true",
                        help="stop at the LLM rate limit instead of waiting for it to reset")
    args = parser.parse_args()

    if args.summary:
        write_report()
        return
    try:
        api("GET", "/incidents", params={"limit": 1})
    except httpx.HTTPError:
        sys.exit(f"The IncidentIQ server is not reachable at {API}. "
                 "Start it first: uvicorn webhook.app:app --port 8080")

    done = {}
    for r in load_results():
        done[r["scenario"]] = done.get(r["scenario"], 0) + 1
    todo = [(s, n) for s in (args.only or SCENARIOS) for n in range(done.get(s, 0), args.runs)]
    if not todo:
        print("Nothing to do: every scenario already has enough runs.")
        write_report()
        return

    RESULTS.parent.mkdir(exist_ok=True)
    print(f"{len(todo)} runs to do. Stopping Alertmanager so real alerts don't interfere.")
    run(["docker", "compose", "stop", "alertmanager"])
    try:
        for i, (scenario, n) in enumerate(todo, 1):
            print(f"\n[{i}/{len(todo)}] {scenario}, run {n + 1}")
            failures = 0
            while True:  # repeat the run if the LLM rate limit or a failure interrupts it
                try:
                    result = run_scenario(scenario)
                    break
                except RateLimited as error:
                    if args.no_wait:
                        raise
                    wait = retry_after(str(error)) + 60
                    if "per day" in str(error):  # the daily limit refills slowly: wait for a full run's worth
                        wait = max(wait, 3 * 3600)
                    resume = datetime.now() + timedelta(seconds=wait)
                    print(f"    LLM rate limit reached; waiting until {resume:%H:%M} and repeating this run")
                    chaos("reset")
                    time.sleep(wait)
                except RunFailed as error:
                    failures += 1
                    if failures >= 15:
                        sys.exit(f"    this run keeps failing ({error}); stopping")
                    print(f"    run failed ({error}); waiting 2 min and repeating it")
                    chaos("reset")
                    time.sleep(120)
            with open(RESULTS, "a", encoding="utf-8") as f:
                f.write(json.dumps(result) + "\n")
            mark = "OK" if result["root_ok"] and result["action_ok"] else "WRONG"
            print(f"    {mark}: {result['root_cause']} ({result['cause_type']}), "
                  f"fix {result['suggested_action']}, {result['time_to_rca_s']}s, "
                  f"{result['tool_calls']} tool calls")
    except RateLimited:
        print("\nThe LLM rate limit was reached (--no-wait). Results so far are saved; "
              "run the same command later to continue.")
    finally:
        chaos("reset")
        run(["docker", "compose", "start", "alertmanager"])
        write_report()


if __name__ == "__main__":
    main()
