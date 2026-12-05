import hashlib
import hmac
import json
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Literal, Optional

import httpx
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

BILLING_WEBHOOK_URL = os.environ.get("BILLING_WEBHOOK_URL", "http://billing:8002/v1/webhooks/payment")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "dev-secret")

client: httpx.AsyncClient | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global client
    client = httpx.AsyncClient(timeout=10.0)
    try:
        yield
    finally:
        await client.aclose()


app = FastAPI(title="mock-gateway", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


class PayRequest(BaseModel):
    invoice_id: str
    amount: float
    gatewayRef: Optional[str] = None
    provider: Literal["GCASH", "CARD"] = "GCASH"
    mode: Literal["valid", "bad_signature", "duplicate"] = "valid"


def _sign(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/simulate/pay")
async def simulate_pay(req: PayRequest):
    ref = req.gatewayRef or "GW-" + uuid.uuid4().hex
    payload = {
        "gatewayRef": ref,
        "invoice_id": req.invoice_id,
        "amount": req.amount,
        "provider": req.provider,
        "status": "SUCCESS",
        "paid_at": datetime.now(timezone.utc).isoformat(),
    }
    body = json.dumps(payload, separators=(",", ":")).encode()
    secret = "wrong-" + WEBHOOK_SECRET if req.mode == "bad_signature" else WEBHOOK_SECRET
    headers = {"Content-Type": "application/json", "X-Signature": _sign(secret, body)}
    times = 2 if req.mode == "duplicate" else 1
    sent = []
    for _ in range(times):
        t0 = time.perf_counter()
        try:
            r = await client.post(BILLING_WEBHOOK_URL, content=body, headers=headers)
            try:
                resp_body = r.json()
            except ValueError:
                resp_body = r.text
            status = r.status_code
        except httpx.HTTPError as exc:
            status, resp_body = 502, {"error": str(exc)}
        sent.append({"status_code": status, "body": resp_body,
                     "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2)})
    return {"gatewayRef": ref, "sent": sent}
