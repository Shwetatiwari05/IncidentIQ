import os
import sqlite3
import uuid

import httpx
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

from common import log, setup

SERVICE = "orders"
PAYMENT_URL = os.getenv("PAYMENT_URL", "http://localhost:8002")
INVENTORY_URL = os.getenv("INVENTORY_URL", "http://localhost:8003")
NOTIFICATION_URL = os.getenv("NOTIFICATION_URL", "http://localhost:8004")
DB_PATH = os.getenv("DB_PATH", "../data/orders.db")  # chaos sets a wrong path = bad config

PRICES = {"book": 499.0, "pen": 49.0, "bag": 1299.0}

app = FastAPI(title="orders")
setup(app, SERVICE)


class OrderRequest(BaseModel):
    item: str
    qty: int = 1
    email: str


def save_order(order_id: str, item: str, qty: int, amount: float):
    """Store the order in SQLite. Fails if DB_PATH points to a folder that doesn't exist."""
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS orders "
                     "(id TEXT PRIMARY KEY, item TEXT, qty INTEGER, amount REAL)")
        conn.execute("INSERT INTO orders VALUES (?, ?, ?, ?)", (order_id, item, qty, amount))
        conn.commit()
    finally:
        conn.close()


async def call(client: httpx.AsyncClient, method: str, name: str, url: str, rid: str, **kwargs):
    """Call another service, passing the request ID. Logs and returns 502 if it is unreachable."""
    try:
        return await client.request(method, url, headers={"x-request-id": rid}, **kwargs)
    except httpx.HTTPError as e:
        log(SERVICE, "ERROR", f"{name} call failed: {e!r}", request_id=rid)
        raise HTTPException(status_code=502, detail=f"{name} unavailable")


@app.post("/order")
async def create_order(req: OrderRequest, request: Request):
    rid = request.state.request_id
    if req.item not in PRICES:
        raise HTTPException(status_code=404, detail="unknown item")

    order_id = "ord_" + uuid.uuid4().hex[:8]
    amount = PRICES[req.item] * req.qty

    async with httpx.AsyncClient(timeout=10) as client:
        # 1. Check stock
        r = await call(client, "GET", "inventory", f"{INVENTORY_URL}/stock/{req.item}", rid)
        if r.status_code != 200:
            log(SERVICE, "ERROR", f"inventory returned {r.status_code}", order_id=order_id, request_id=rid)
            raise HTTPException(status_code=502, detail="inventory failed")
        if r.json().get("available", 0) < req.qty:
            log(SERVICE, "WARN", "out of stock", order_id=order_id, item=req.item, request_id=rid)
            raise HTTPException(status_code=409, detail="out of stock")

        # 2. Take payment
        r = await call(client, "POST", "payment", f"{PAYMENT_URL}/pay", rid,
                       json={"order_id": order_id, "amount": amount, "email": req.email})
        if r.status_code != 200:
            log(SERVICE, "ERROR", f"payment returned {r.status_code}", order_id=order_id, request_id=rid)
            raise HTTPException(status_code=502, detail="payment failed")

        # 3. Save the order
        save_order(order_id, req.item, req.qty, amount)

        # 4. Send confirmation email (a failure here does not cancel the order)
        try:
            r = await client.post(f"{NOTIFICATION_URL}/notify",
                                  json={"order_id": order_id, "email": req.email},
                                  headers={"x-request-id": rid}, timeout=2)
            if r.status_code != 200:
                log(SERVICE, "WARN", f"notification returned {r.status_code}", order_id=order_id, request_id=rid)
        except httpx.HTTPError as e:
            log(SERVICE, "WARN", f"notification failed: {e!r}", order_id=order_id, request_id=rid)

    log(SERVICE, "INFO", "order placed", order_id=order_id, item=req.item,
        amount=amount, request_id=rid)
    return {"order_id": order_id, "status": "confirmed", "amount": amount}