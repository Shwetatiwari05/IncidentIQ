import json
import os
import time
import traceback
import uuid
from datetime import datetime, timezone

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

LOG_DIR = os.getenv("LOG_DIR", "../logs")
os.makedirs(LOG_DIR, exist_ok=True)

# Log rotation: when a log file reaches this size it is renamed to <service>.log.1
# (replacing the previous one) and a fresh file is started, so logs never grow without limit.
MAX_LOG_BYTES = int(os.getenv("MAX_LOG_MB", "10")) * 1024 * 1024

# Prometheus metrics (every service exposes these on its /metrics endpoint)
REQUESTS = Counter("http_requests_total", "Total HTTP requests", ["service", "path", "status"])
LATENCY = Histogram("http_request_duration_seconds", "Request latency in seconds", ["service", "path"])
SERVICE_INFO = Gauge("service_info", "Version currently running", ["service", "version"])

SKIP_PATHS = {"/metrics", "/health", "/docs", "/openapi.json"}


def rotate_if_big(path: str):
    """Keep at most two files per service: the current one and one older copy."""
    try:
        if os.path.getsize(path) >= MAX_LOG_BYTES:
            os.replace(path, path + ".1")
    except FileNotFoundError:
        pass  # no file yet, nothing to rotate


def log(service: str, level: str, msg: str, **extra):
    """Append one JSON line to logs/<service>.log."""
    line = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "service": service,
        "level": level,
        "msg": msg,
        **extra,
    }
    path = os.path.join(LOG_DIR, f"{service}.log")
    rotate_if_big(path)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(line) + "\n")


def setup(app: FastAPI, service: str):
    """Call once per service at startup to add logging, metrics and a health check."""
    version = os.getenv("VERSION", "v1.0")
    SERVICE_INFO.labels(service, version).set(1)
    log(service, "INFO", f"{service} started", version=version)

    @app.get("/metrics", include_in_schema=False)
    def metrics():
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/health")
    def health():
        return {"service": service, "status": "ok", "version": version}

    @app.middleware("http")
    async def observe(request: Request, call_next):
        path = request.url.path
        if path in SKIP_PATHS:
            return await call_next(request)

        request_id = request.headers.get("x-request-id", uuid.uuid4().hex[:8])
        request.state.request_id = request_id
        start = time.perf_counter()

        try:
            response = await call_next(request)
            status = response.status_code
        except Exception as e:  # unhandled crashes in the route are caught here
            status = 500
            log(service, "ERROR", f"unhandled error: {e}", path=path,
                request_id=request_id, version=version,
                trace=traceback.format_exc()[-800:])
            response = JSONResponse({"error": "internal server error"}, status_code=500)

        elapsed = time.perf_counter() - start
        ms = int(elapsed * 1000)
        REQUESTS.labels(service, path, str(status)).inc()
        LATENCY.labels(service, path).observe(elapsed)

        level = "ERROR" if status >= 500 else "WARN" if ms > 1000 else "INFO"
        log(service, level, f"{request.method} {path} -> {status}",
            latency_ms=ms, status=status, request_id=request_id, version=version)

        response.headers["x-request-id"] = request_id
        return response