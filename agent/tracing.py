"""Optional Langfuse tracing for the agent.

With LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY in .env, every graph run is sent to Langfuse:
each node, each LLM call (input, output, tokens, time) and each tool result, nested as a tree.
Runs of the same incident share a session (its incident ID), so the investigation and the part
after human approval show up together. Without the keys, nothing changes.
"""
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")


def enabled() -> bool:
    return bool(os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY"))


def run_config(incident_id: str, alert: dict, step: str) -> dict:
    """Extra LangGraph config that sends this run to Langfuse (empty if tracing is off)."""
    if not enabled():
        return {}
    from langfuse.langchain import CallbackHandler

    return {
        "callbacks": [CallbackHandler()],
        "run_name": f"{alert['alertname']} on {alert['service']} ({step})",  # the trace's name
        "metadata": {
            "langfuse_session_id": incident_id,
            "langfuse_tags": [alert["alertname"], alert["service"], step],
        },
    }


def flush():
    """Send buffered traces now instead of waiting for the background exporter."""
    if enabled():
        from langfuse import get_client

        try:
            get_client().flush()
        except Exception as error:  # tracing must never break an investigation
            print(f"Langfuse flush failed: {error!r}")