import os

import httpx
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

from common import log, setup

SERVICE = "gateway"
ORDERS_URL = os.getenv("ORDERS_URL", "http://localhost:8001")

app = FastAPI(title="gateway")
setup(app, SERVICE)


class CheckoutRequest(BaseModel):
    item: str
    qty: int = 1
    email: str


@app.post("/checkout")
async def checkout(req: CheckoutRequest, request: Request):
    """Entry point for customers. Forwards the order to the orders service."""
    rid = request.state.request_id
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(f"{ORDERS_URL}/order", json=req.model_dump(),
                                  headers={"x-request-id": rid})
    except httpx.HTTPError as e:
        log(SERVICE, "ERROR", f"orders call failed: {e!r}", request_id=rid)
        raise HTTPException(status_code=502, detail="orders service unavailable")

    if r.status_code != 200:
        log(SERVICE, "ERROR", f"orders returned {r.status_code}", request_id=rid)
        raise HTTPException(status_code=502, detail="checkout failed")
    return r.json()