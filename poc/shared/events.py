"""RabbitMQ helpers shared by all services.

Topology (contract, do not change without updating every service):
  exchange  yb.events   topic, durable   -- all domain events
  routing keys: booking.created, booking.confirmed, billing.payment.confirmed, ...
  Each consumer declares its own durable queue and bindings.
"""
import asyncio
import json
import logging
import os
import uuid

import aio_pika

EXCHANGE = "yb.events"
log = logging.getLogger("events")


class EventBus:
    def __init__(self, url: str | None = None):
        self.url = url or os.environ["AMQP_URL"]
        self.conn: aio_pika.abc.AbstractRobustConnection | None = None
        self.channel: aio_pika.abc.AbstractChannel | None = None
        self.exchange: aio_pika.abc.AbstractExchange | None = None

    async def connect(self, attempts: int = 30) -> None:
        for i in range(attempts):
            try:
                self.conn = await aio_pika.connect_robust(self.url)
                break
            except Exception as exc:  # broker not ready yet
                log.warning("AMQP connect failed (%s), retry %d", exc, i + 1)
                await asyncio.sleep(1)
        else:
            raise RuntimeError("could not connect to RabbitMQ")
        self.channel = await self.conn.channel(publisher_confirms=True)
        self.exchange = await self.channel.declare_exchange(
            EXCHANGE, aio_pika.ExchangeType.TOPIC, durable=True
        )

    async def publish(self, routing_key: str, payload: dict,
                      message_id: str | None = None, headers: dict | None = None) -> str:
        message_id = message_id or str(uuid.uuid4())
        msg = aio_pika.Message(
            body=json.dumps(payload, default=str).encode(),
            content_type="application/json",
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            message_id=message_id,
            headers=headers or {},
        )
        await self.exchange.publish(msg, routing_key=routing_key)
        return message_id

    async def declare_queue(self, name: str, bindings: list[str], **kwargs):
        queue = await self.channel.declare_queue(name, durable=True, **kwargs)
        for key in bindings:
            await queue.bind(self.exchange, routing_key=key)
        return queue

    async def close(self) -> None:
        if self.conn:
            await self.conn.close()
