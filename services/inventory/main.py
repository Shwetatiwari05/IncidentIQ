import asyncio
import os

import redis.asyncio as redis
from fastapi import FastAPI, Request
from prometheus_client import Counter
from redis.exceptions import RedisError

from common import log, setup

SERVICE = "inventory"
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379")
CACHE_TTL = 60  # seconds a cached value stays valid

STOCK = {"book": 120, "pen": 500, "bag": 35}  # stands in for a slow database

CACHE_LOOKUPS = Counter("cache_requests_total", "Redis cache lookups", ["service", "result"])

app = FastAPI(title="inventory")
setup(app, SERVICE)
cache = redis.from_url(REDIS_URL, socket_timeout=0.5, socket_connect_timeout=0.5,
                       decode_responses=True)


async def read_from_db(item: str) -> int:
    await asyncio.sleep(0.3)  # the database is slower than the cache
    return STOCK.get(item, 0)


@app.get("/stock/{item}")
async def stock(item: str, request: Request):
    rid = request.state.request_id
    key = f"stock:{item}"
    try:
        cached = await cache.get(key)
        if cached is not None:
            CACHE_LOOKUPS.labels(SERVICE, "hit").inc()
            return {"item": item, "available": int(cached), "source": "cache"}

        CACHE_LOOKUPS.labels(SERVICE, "miss").inc()
        qty = await read_from_db(item)
        await cache.set(key, qty, ex=CACHE_TTL)
        return {"item": item, "available": qty, "source": "db"}

    except RedisError as e:
        # Redis is down: fall back to a full, uncached database query (much slower)
        CACHE_LOOKUPS.labels(SERVICE, "error").inc()
        log(SERVICE, "ERROR", f"redis unavailable: {e!r}", item=item, request_id=rid)
        await asyncio.sleep(1.2)
        return {"item": item, "available": STOCK.get(item, 0), "source": "db-fallback"}