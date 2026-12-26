"""Loads the description of the system IncidentIQ watches (systems/*.yaml).

Default: systems/demo.yaml. To watch another system:
    INCIDENTIQ_SYSTEM=systems/other.yaml uvicorn webhook.app:app --port 8080
"""
import os
from functools import lru_cache
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
REQUIRED = ["name", "prometheus_url", "alertmanager_url", "logs", "deploys_file",
            "services", "app_services", "alert_order", "metrics", "actions"]
SUPPORTED_ACTIONS = {"docker_compose"}


def check(cfg: dict, path: Path):
    """Fail early with a clear message if the system file is incomplete or inconsistent."""
    missing = [k for k in REQUIRED if k not in cfg]
    if missing:
        raise ValueError(f"{path.name}: missing {', '.join(missing)}")

    problems = []
    services = cfg["services"]
    for name, info in services.items():
        for target in (info or {}).get("calls", []):
            if target not in services:
                problems.append(f"{name} calls unknown service '{target}'")

    actions = cfg["actions"]
    named = (cfg["app_services"] + cfg["alert_order"]
             + list(actions.get("rollback", {})) + actions.get("restart", []))
    problems += [f"unknown service '{s}'" for s in dict.fromkeys(named) if s not in services]

    for name, metric in cfg["metrics"].items():
        if "$service" not in metric.get("query", ""):
            problems.append(f"metric '{name}': query must contain $service")

    if actions.get("type") not in SUPPORTED_ACTIONS:
        problems.append(f"actions.type must be one of {sorted(SUPPORTED_ACTIONS)}")

    if problems:
        raise ValueError(f"{path.name}: " + "; ".join(problems))


@lru_cache
def load() -> dict:
    path = Path(os.getenv("INCIDENTIQ_SYSTEM", ROOT / "systems" / "demo.yaml"))
    if not path.is_absolute():
        path = ROOT / path
    cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
    check(cfg, path)
    return cfg