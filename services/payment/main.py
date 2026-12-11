import asyncio
import os
import random
import uuid

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

from common import log, setup

SERVICE = "payment"
DELAY = float(os.getenv("PAY_DELAY", "0"))            # chaos  = "bad deploy" 
ERROR_RATE = float(os.getenv("PAY_ERROR_RATE", "0"))  # 0.0 to 1.0, for chaos testing

app = FastAPI(title="payment")
setup(app, SERVICE)


class PayRequest(BaseModel):
    order_id: str
    amount: float
    email: str


@app.post("/pay")
async def pay(req: PayRequest, request: Request):
    rid = request.state.request_id

    await asyncio.sleep(random.uniform(0.02, 0.08))  # normal processing time
    if DELAY:
        await asyncio.sleep(DELAY)                     # bad deploy, slow processing time

    if random.random() < ERROR_RATE:
        log(SERVICE, "ERROR", "payment gateway returned failure",
            order_id=req.order_id, request_id=rid)
        raise HTTPException(status_code=500, detail="payment failed")

    payment_id = "pay_" + uuid.uuid4().hex[:10]
    log(SERVICE, "INFO", "payment processed", order_id=req.order_id,
        amount=req.amount, customer_email=req.email,  # PII, guardrail will redact afterwards
        payment_id=payment_id, request_id=rid)
    return {"status": "paid", "payment_id": payment_id}