import asyncio
import hashlib
import json
import logging
from contextlib import asynccontextmanager
from typing import Optional

import aio_pika
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from shared.common import create_pool
from shared.events import EventBus

log = logging.getLogger("notification")
QUEUE = "notification.q"
DLQ = "notification.dlq"
MAX_RETRIES = 3

bus: EventBus | None = None
pool = None


def _message_id(message: aio_pika.abc.AbstractIncomingMessage) -> str:
    return message.message_id or hashlib.sha256(message.body).hexdigest()


async def _republish(message, routing_key: str, headers: dict):
    out = aio_pika.Message(
        body=message.body,
        content_type=message.content_type or "application/json",
        delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
        message_id=_message_id(message),
        headers=headers,
    )
    await bus.channel.default_exchange.publish(out, routing_key=routing_key)


async def handle(message: aio_pika.abc.AbstractIncomingMessage):
    headers = dict(message.headers or {})
    attempt = int(headers.get("x-retry", 0))
    message_id = _message_id(message)
    orig_rk = headers.get("x-original-routing-key") or message.routing_key or ""
    if isinstance(orig_rk, bytes):
        orig_rk = orig_rk.decode()
    try:
        payload = json.loads(message.body)
        if isinstance(payload, dict) and payload.get("poison") is True:
            raise ValueError("poison message")
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO notification.deliveries(message_id, routing_key, payload) "
                "VALUES ($1, $2, $3::jsonb) ON CONFLICT (message_id) DO NOTHING",
                message_id, orig_rk, json.dumps(payload),
            )
        await message.ack()
        return
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        try:
            async with pool.acquire() as conn:
                await conn.execute(
                    "INSERT INTO notification.failures(message_id, routing_key, attempt, error) "
                    "VALUES ($1, $2, $3, $4)",
                    message_id, orig_rk, attempt, error,
                )
            if attempt < MAX_RETRIES:
                await asyncio.sleep(0.2)
                await _republish(message, QUEUE, {
                    **headers, "x-retry": attempt + 1, "x-original-routing-key": orig_rk})
            else:
                await _republish(message, DLQ, {
                    **headers, "x-retry": attempt, "x-original-routing-key": orig_rk,
                    "x-error": error})
            await message.ack()  # only after republish succeeded
        except Exception:
            log.exception("failure handling failed; requeueing")
            await message.nack(requeue=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global bus, pool
    pool = await create_pool()
    bus = EventBus()
    await bus.connect()
    await bus.channel.set_qos(prefetch_count=10)
    await bus.channel.declare_queue(DLQ, durable=True)
    queue = await bus.declare_queue(QUEUE, ["booking.#", "billing.#"])
    await queue.consume(handle)
    try:
        yield
    finally:
        await bus.close()
        await pool.close()


app = FastAPI(title="notification", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


@app.get("/health")
async def health():
    return {"status": "ok"}


async def _depth(name: str) -> int:
    ch = await bus.conn.channel()
    try:
        q = await ch.declare_queue(name, passive=True)
        return q.declaration_result.message_count
    finally:
        await ch.close()


@app.get("/v1/stats")
async def stats():
    async with pool.acquire() as conn:
        delivered = await conn.fetchval("SELECT count(*) FROM notification.deliveries")
        failed = await conn.fetchval("SELECT count(*) FROM notification.failures")
    return {"delivered": delivered, "failed_attempts": failed,
            "dlq_depth": await _depth(DLQ), "queue_depth": await _depth(QUEUE)}


@app.get("/v1/notifications")
async def notifications(limit: int = 20):
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, message_id, routing_key, payload::text AS payload, delivered_at "
            "FROM notification.deliveries ORDER BY id DESC LIMIT $1", limit)
    return [{**dict(r), "payload": json.loads(r["payload"]),
             "delivered_at": r["delivered_at"].isoformat()} for r in rows]


@app.get("/v1/failures")
async def failures(message_id: str):
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, message_id, routing_key, attempt, error, failed_at "
            "FROM notification.failures WHERE message_id = $1 ORDER BY attempt, id", message_id)
    return [{**dict(r), "failed_at": r["failed_at"].isoformat()} for r in rows]


class PublishRequest(BaseModel):
    routing_key: str
    payload: dict
    message_id: Optional[str] = None


@app.post("/internal/v1/test/publish")
async def test_publish(req: PublishRequest):
    mid = await bus.publish(req.routing_key, req.payload, message_id=req.message_id)
    return {"message_id": mid}
