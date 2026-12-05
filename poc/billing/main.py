"""Billing service (port 8002).

Webhook integrity (BR5):
  * X-Signature = hex(HMAC-SHA256(raw request body, WEBHOOK_SECRET)), checked with a
    constant-time compare BEFORE the body is parsed. Missing/bad signature -> 401.
  * gatewayRef idempotency: billing.payments.gateway_ref is UNIQUE. The payment row is
    inserted with ON CONFLICT DO NOTHING inside the same transaction that marks the
    invoice PAID, so a duplicate webhook can never apply a second effect or publish a
    second billing.payment.confirmed event.
"""
import hashlib
import hmac
import json
import logging
import os
import uuid
from contextlib import asynccontextmanager
from decimal import Decimal

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, ValidationError

from shared.common import create_pool, problem
from shared.events import EventBus

log = logging.getLogger("billing")
state: dict = {}


class InvoiceIn(BaseModel):
    reservation_id: uuid.UUID
    amount: Decimal = Field(gt=0)


class WebhookIn(BaseModel):
    gatewayRef: str = Field(min_length=1, max_length=128)
    invoice_id: uuid.UUID
    amount: Decimal = Field(gt=0)
    provider: str = Field(default="GCASH", max_length=16)
    status: str


@asynccontextmanager
async def lifespan(app: FastAPI):
    state["pool"] = await create_pool()
    state["secret"] = os.environ["WEBHOOK_SECRET"].encode()
    bus = EventBus()
    await bus.connect()
    state["bus"] = bus
    yield
    await bus.close()
    await state["pool"].close()


app = FastAPI(title="YB Billing", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/internal/v1/ping")
async def ping():
    """Used by TC-11: one DB round trip, like a minimal real internal call."""
    await state["pool"].fetchval("SELECT 1")
    return {"pong": True}


@app.post("/internal/v1/invoices", status_code=201)
async def create_invoice(body: InvoiceIn):
    row = await state["pool"].fetchrow(
        """INSERT INTO billing.invoices (reservation_id, amount) VALUES ($1, $2)
           ON CONFLICT (reservation_id) DO UPDATE SET reservation_id = EXCLUDED.reservation_id
           RETURNING id, reservation_id, amount, status""",
        body.reservation_id, body.amount)
    return {"invoice_id": str(row["id"]), "reservation_id": str(row["reservation_id"]),
            "amount": float(row["amount"]), "status": row["status"]}


@app.get("/v1/invoices/{invoice_id}")
async def get_invoice(invoice_id: uuid.UUID):
    pool = state["pool"]
    inv = await pool.fetchrow("SELECT * FROM billing.invoices WHERE id = $1", invoice_id)
    if inv is None:
        return problem(404, "Invoice not found")
    pays = await pool.fetch(
        "SELECT gateway_ref, amount, provider, received_at FROM billing.payments WHERE invoice_id = $1",
        invoice_id)
    return {"invoice_id": str(inv["id"]), "reservation_id": str(inv["reservation_id"]),
            "amount": float(inv["amount"]), "status": inv["status"], "paid_at": inv["paid_at"],
            "payments": [dict(p) | {"amount": float(p["amount"])} for p in pays]}


def _valid_signature(raw: bytes, header: str | None) -> bool:
    if not header:
        return False
    expected = hmac.new(state["secret"], raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.strip().lower())


@app.post("/v1/webhooks/payments")
async def payment_webhook(request: Request):
    raw = await request.body()
    if not _valid_signature(raw, request.headers.get("X-Signature")):
        log.warning("webhook rejected: bad signature")
        return problem(401, "Invalid signature", "X-Signature does not match the request body")
    try:
        evt = WebhookIn.model_validate_json(raw)
    except ValidationError as exc:
        return problem(400, "Invalid webhook body", str(exc.errors(include_url=False)))
    if evt.status != "SUCCESS":
        return {"accepted": True, "ignored": f"status {evt.status}"}

    pool = state["pool"]
    async with pool.acquire() as conn:
        async with conn.transaction():
            inv = await conn.fetchrow(
                "SELECT id, reservation_id, amount, status FROM billing.invoices WHERE id = $1 FOR UPDATE",
                evt.invoice_id)
            if inv is None:
                return problem(404, "Invoice not found")
            inserted = await conn.fetchval(
                """INSERT INTO billing.payments (invoice_id, gateway_ref, amount, provider)
                   VALUES ($1, $2, $3, $4) ON CONFLICT (gateway_ref) DO NOTHING RETURNING id""",
                evt.invoice_id, evt.gatewayRef, evt.amount, evt.provider)
            if inserted is None:
                return {"accepted": True, "duplicate": True, "gatewayRef": evt.gatewayRef}
            if inv["status"] == "PAID":
                # A different gatewayRef for an invoice that is already paid: keep the
                # record (refund case) but do not change state or emit a second event.
                return {"accepted": True, "duplicate": False, "already_paid": True,
                        "gatewayRef": evt.gatewayRef}
            if Decimal(inv["amount"]) != evt.amount:
                raise_amount = True
            else:
                raise_amount = False
                await conn.execute(
                    "UPDATE billing.invoices SET status = 'PAID', paid_at = now() WHERE id = $1",
                    evt.invoice_id)
        # transaction committed here (an amount mismatch also commits the payment row
        # for audit, invoice stays PENDING)
    if raise_amount:
        return problem(422, "Amount mismatch",
                       f"invoice amount {inv['amount']} != paid {evt.amount}")

    # Publish after commit. Production would use a transactional outbox so a crash
    # between commit and publish cannot lose the event (noted in RESULTS.md).
    await state["bus"].publish(
        "billing.payment.confirmed",
        {"invoice_id": str(evt.invoice_id), "reservation_id": str(inv["reservation_id"]),
         "amount": float(evt.amount), "provider": evt.provider, "gatewayRef": evt.gatewayRef},
        message_id=f"billing.payment.confirmed:{evt.gatewayRef}",
    )
    return {"accepted": True, "duplicate": False, "gatewayRef": evt.gatewayRef,
            "invoice_status": "PAID"}
