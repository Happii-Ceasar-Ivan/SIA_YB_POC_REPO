"""Booking service (port 8001).

No-double-booking guard (BR1), two layers:
  1. Redis lock  SET lock:vehicle:{id} <token> NX PX 5000  -- serialises contenders
     for one vehicle so most of them get a fast, clean 409 from the overlap check.
  2. PostgreSQL EXCLUDE constraint `no_double_booking` (db/init.sql) -- the real
     guarantee. Even if the lock expires or Redis is down, an overlapping insert
     fails with exclusion_violation and is turned into 409.
Idempotency-Key: the first response for a key is stored and replayed verbatim.
"""
import asyncio
import hashlib
import json
import logging
import os
import random
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from math import ceil
from pathlib import Path

import asyncpg
import httpx
import redis.asyncio as aioredis
from fastapi import FastAPI, Header, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field, model_validator

from shared.common import create_pool, problem
from shared.events import EventBus

log = logging.getLogger("booking")
LOCK_TTL_MS = 5000
LOCK_WAIT_S = 3.0
DEMO_DIR = Path(__file__).resolve().parent.parent / "demo"

# Release only if we still own the lock (token compare), atomically.
RELEASE_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""


class ReservationIn(BaseModel):
    vehicle_id: int = Field(gt=0)
    customer_id: str = Field(min_length=1, max_length=64)
    start: datetime
    end: datetime

    @model_validator(mode="after")
    def check_range(self):
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise ValueError("start and end must include a timezone offset")
        if self.end <= self.start:
            raise ValueError("end must be after start")
        return self


state: dict = {}


async def on_payment_confirmed(message) -> None:
    """billing.payment.confirmed -> reservation CONFIRMED, publish booking.confirmed."""
    async with message.process(requeue=True):
        evt = json.loads(message.body)
        row = await state["pool"].fetchrow(
            """UPDATE booking.reservations SET status = 'CONFIRMED'
               WHERE id = $1 AND status = 'PENDING_PAYMENT'
               RETURNING id, vehicle_id, customer_id""",
            uuid.UUID(evt["reservation_id"]),
        )
        if row:  # only the first delivery changes state (idempotent consumer)
            await state["bus"].publish(
                "booking.confirmed",
                {"reservation_id": str(row["id"]), "vehicle_id": row["vehicle_id"],
                 "customer_id": row["customer_id"], "gatewayRef": evt.get("gatewayRef")},
                message_id=f"booking.confirmed:{row['id']}",
            )


@asynccontextmanager
async def lifespan(app: FastAPI):
    state["pool"] = await create_pool()
    state["redis"] = aioredis.from_url(os.environ["REDIS_URL"])
    state["release"] = state["redis"].register_script(RELEASE_LUA)
    state["http"] = httpx.AsyncClient(base_url=os.environ["BILLING_URL"], timeout=5.0)
    bus = EventBus()
    await bus.connect()
    state["bus"] = bus
    q = await bus.declare_queue("booking.payment.q", ["billing.payment.confirmed"])
    await q.consume(on_payment_confirmed)
    yield
    await state["http"].aclose()
    await state["redis"].aclose()
    await bus.close()
    await state["pool"].close()


app = FastAPI(title="YB Booking", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"],
                   allow_headers=["*"], expose_headers=["*"])


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/demo", include_in_schema=False)
async def demo():
    return FileResponse(DEMO_DIR / "index.html")


@app.get("/v1/vehicles/availability")
async def availability(start: datetime, end: datetime, branch: str | None = None,
                       vehicle_class: str | None = None):
    if start.tzinfo is None or end.tzinfo is None or end <= start:
        return problem(400, "Invalid range", "start/end need timezone and end > start")
    rows = await state["pool"].fetch(
        """SELECT v.id, v.plate, v.vehicle_class, v.branch, v.daily_rate
           FROM booking.vehicles v
           WHERE ($3::text IS NULL OR v.branch = $3)
             AND ($4::text IS NULL OR v.vehicle_class = $4)
             AND NOT EXISTS (
               SELECT 1 FROM booking.reservations r
               WHERE r.vehicle_id = v.id AND r.status <> 'CANCELLED'
                 AND tstzrange(r.start_at, r.end_at, '[)') && tstzrange($1, $2, '[)'))
           ORDER BY v.id""",
        start, end, branch, vehicle_class,
    )
    # Serialise directly: FastAPI's generic jsonable_encoder walking every row was
    # the largest per-request CPU cost on this read path (H2 remediation).
    body = {"start": start.isoformat(), "end": end.isoformat(), "count": len(rows),
            "vehicles": [{"id": r["id"], "plate": r["plate"], "vehicle_class": r["vehicle_class"],
                          "branch": r["branch"], "daily_rate": float(r["daily_rate"])} for r in rows]}
    return Response(json.dumps(body, separators=(",", ":")), media_type="application/json")


def _request_hash(body: ReservationIn) -> str:
    canon = json.dumps(body.model_dump(mode="json"), sort_keys=True)
    return hashlib.sha256(canon.encode()).hexdigest()


async def _stored(conn, key: str, req_hash: str):
    """Replay a stored idempotent response, or 422 if the key was reused with another body."""
    row = await conn.fetchrow(
        "SELECT request_hash, response_status, response_body FROM booking.idempotency_keys WHERE key = $1",
        key)
    if row is None:
        return None
    if row["request_hash"] != req_hash:
        return problem(422, "Idempotency-Key reused", "This key was used with a different request body")
    return JSONResponse(json.loads(row["response_body"]), status_code=row["response_status"],
                        headers={"Idempotent-Replay": "true"})


async def _acquire_lock(vehicle_id: int) -> str | None:
    token = uuid.uuid4().hex
    deadline = time.monotonic() + LOCK_WAIT_S
    while time.monotonic() < deadline:
        if await state["redis"].set(f"lock:vehicle:{vehicle_id}", token, nx=True, px=LOCK_TTL_MS):
            return token
        await asyncio.sleep(0.005 + random.random() * 0.015)
    return None


@app.post("/v1/reservations", status_code=201)
async def create_reservation(body: ReservationIn,
                             idempotency_key: str | None = Header(default=None, max_length=128)):
    if not idempotency_key:
        return problem(400, "Missing Idempotency-Key", "Send an Idempotency-Key header")
    pool: asyncpg.Pool = state["pool"]
    req_hash = _request_hash(body)

    # Fast path: replay before touching the lock.
    async with pool.acquire() as conn:
        replay = await _stored(conn, idempotency_key, req_hash)
        if replay is not None:
            return replay
        vehicle = await conn.fetchrow("SELECT id, daily_rate FROM booking.vehicles WHERE id = $1",
                                      body.vehicle_id)
    if vehicle is None:
        return problem(404, "Vehicle not found", f"vehicle_id {body.vehicle_id} does not exist")

    token = await _acquire_lock(body.vehicle_id)
    # If the lock is not obtained in time we still continue: the DB constraint is
    # the guarantee; the lock is only an optimisation. We record it for the results.
    lock_used = token is not None
    try:
        async with pool.acquire() as conn:
            replay = await _stored(conn, idempotency_key, req_hash)  # re-check under lock
            if replay is not None:
                return replay
            days = max(1, ceil((body.end - body.start).total_seconds() / 86400))
            amount = Decimal(vehicle["daily_rate"]) * days
            try:
                async with conn.transaction():
                    res = await conn.fetchrow(
                        """INSERT INTO booking.reservations (vehicle_id, customer_id, start_at, end_at, amount)
                           VALUES ($1, $2, $3, $4, $5) RETURNING id, status, amount""",
                        body.vehicle_id, body.customer_id, body.start, body.end, amount)
                    resp = {"reservation_id": str(res["id"]), "status": res["status"],
                            "amount": float(res["amount"]), "vehicle_id": body.vehicle_id,
                            "start": body.start.isoformat(), "end": body.end.isoformat(),
                            "invoice_id": None}
                    await conn.execute(
                        """INSERT INTO booking.idempotency_keys (key, request_hash, response_status, response_body)
                           VALUES ($1, $2, 201, $3::jsonb)""",
                        idempotency_key, req_hash, json.dumps(resp))
            except asyncpg.exceptions.ExclusionViolationError:
                return problem(409, "Vehicle already booked",
                               "The vehicle has an overlapping reservation for these dates",
                               vehicle_id=body.vehicle_id, lock_used=lock_used)
            except asyncpg.exceptions.UniqueViolationError:
                # Same Idempotency-Key committed concurrently by another request.
                replay = await _stored(conn, idempotency_key, req_hash)
                if replay is not None:
                    return replay
                raise
    finally:
        if token:
            await state["release"](keys=[f"lock:vehicle:{body.vehicle_id}"], args=[token])

    # Outside the lock: synchronous Booking -> Billing call, then the event.
    t0 = time.perf_counter()
    billing_ms = None
    try:
        r = await state["http"].post("/internal/v1/invoices",
                                     json={"reservation_id": resp["reservation_id"], "amount": resp["amount"]})
        billing_ms = round((time.perf_counter() - t0) * 1000, 2)
        if r.status_code in (200, 201):
            resp["invoice_id"] = r.json()["invoice_id"]
            await pool.execute(
                "UPDATE booking.idempotency_keys SET response_body = $2::jsonb WHERE key = $1",
                idempotency_key, json.dumps(resp))
        else:
            log.error("billing returned %s: %s", r.status_code, r.text)
    except httpx.HTTPError as exc:
        log.error("billing call failed: %s", exc)
    await state["bus"].publish("booking.created", resp, message_id=f"booking.created:{resp['reservation_id']}")
    headers = {"X-Billing-Latency-Ms": str(billing_ms)} if billing_ms is not None else {}
    return JSONResponse(resp, status_code=201, headers=headers)


@app.get("/v1/reservations/{reservation_id}")
async def get_reservation(reservation_id: uuid.UUID):
    row = await state["pool"].fetchrow(
        """SELECT id, vehicle_id, customer_id, start_at, end_at, status, amount, created_at
           FROM booking.reservations WHERE id = $1""", reservation_id)
    if row is None:
        return problem(404, "Reservation not found")
    return dict(row) | {"id": str(row["id"]), "amount": float(row["amount"])}


@app.post("/internal/v1/bench/billing-call")
async def bench_billing_call(n: int = Query(200, ge=1, le=2000)):
    """TC-11: n sequential Booking -> Billing calls over a keep-alive connection
    (as a production gRPC channel would be). Latency measured inside Booking."""
    lat = []
    for _ in range(n):
        t0 = time.perf_counter()
        r = await state["http"].get("/internal/v1/ping")
        r.raise_for_status()
        lat.append((time.perf_counter() - t0) * 1000)
    lat.sort()
    pct = lambda p: round(lat[min(len(lat) - 1, ceil(p / 100 * len(lat)) - 1)], 2)
    return {"n": n, "p50_ms": pct(50), "p95_ms": pct(95), "p99_ms": pct(99),
            "max_ms": round(lat[-1], 2), "mean_ms": round(sum(lat) / n, 2)}
