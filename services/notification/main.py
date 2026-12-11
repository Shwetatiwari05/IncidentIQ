import asyncio
import os
import random

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

from common import log, setup

SERVICE = "notification"
ERROR_RATE = float(os.getenv("NOTIFY_ERROR_RATE", "0"))  # 0.0 to 1.0, for chaos

app = FastAPI(title="notification")
setup(app, SERVICE)


class NotifyRequest(BaseModel):
    order_id: str
    email: str


@app.post("/notify")
async def notify(req: NotifyRequest, request: Request):
    rid = request.state.request_id
    await asyncio.sleep(random.uniform(0.01, 0.05))

    if random.random() < ERROR_RATE:
        log(SERVICE, "ERROR", "email provider rejected message",
            order_id=req.order_id, request_id=rid)
        raise HTTPException(status_code=500, detail="email failed")

    log(SERVICE, "INFO", "order confirmation email sent",
        order_id=req.order_id, customer_email=req.email, request_id=rid)
    return {"status": "sent"}