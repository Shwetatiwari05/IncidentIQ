import asyncio
import os
import random

import httpx

GATEWAY_URL = os.getenv("GATEWAY_URL", "http://localhost:8000")
RATE = float(os.getenv("LOAD_RATE", "1"))  # orders per second

ITEMS = ["book", "pen", "bag"]
NAMES = ["aarav", "diya", "kabir", "meera", "rohan", "sana", "vikram", "zoya"]

pending = set()  # keep references so running tasks are not garbage-collected


async def place_order(client: httpx.AsyncClient):
    body = {
        "item": random.choice(ITEMS),
        "qty": random.randint(1, 3),
        "email": f"{random.choice(NAMES)}{random.randint(1, 99)}@example.com",
    }
    try:
        await client.post(f"{GATEWAY_URL}/checkout", json=body, timeout=15)
    except httpx.HTTPError:
        pass  # failures are already recorded in the services' own logs and metrics


async def main():
    print(f"Sending {RATE} orders/sec to {GATEWAY_URL}", flush=True)
    async with httpx.AsyncClient() as client:
        while True:
            task = asyncio.create_task(place_order(client))
            pending.add(task)
            task.add_done_callback(pending.discard)
            await asyncio.sleep(1 / RATE)


if __name__ == "__main__":
    asyncio.run(main())