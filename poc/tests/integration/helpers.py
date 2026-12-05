"""Shared helpers for integration tests and load scripts (host side, needs only httpx)."""
import hashlib
import hmac
import json
import random
import subprocess
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

POC = Path(__file__).resolve().parents[2]
BOOKING = "http://localhost:8001"
BILLING = "http://localhost:8002"
GATEWAY = "http://localhost:8003"
NOTIFY = "http://localhost:8004"
RABBIT = "http://localhost:15672/api"
RABBIT_AUTH = ("guest", "guest")
SECRET = b"poc-webhook-secret-change-me"  # must match docker-compose.yml
PH = timezone(timedelta(hours=8))


def free_window(days: int = 3):
    """Random far-future window on one of the test vehicles (1..10, never seeded)."""
    start = datetime(2030, 1, 1, 8, tzinfo=PH) + timedelta(hours=random.randint(0, 24 * 365 * 20))
    return random.randint(1, 10), start, start + timedelta(days=days)


def reservation_body(vehicle_id, start, end, customer="cust-test"):
    return {"vehicle_id": vehicle_id, "customer_id": customer,
            "start": start.isoformat(), "end": end.isoformat()}


def new_key() -> str:
    return "test-" + uuid.uuid4().hex


def psql(sql: str) -> str:
    out = subprocess.run(
        ["docker", "compose", "exec", "-T", "postgres", "psql", "-U", "yb", "-d", "yb", "-tAc", sql],
        cwd=POC, capture_output=True, text=True, check=True)
    return out.stdout.strip()


def sign(body: bytes, secret: bytes = SECRET) -> str:
    return hmac.new(secret, body, hashlib.sha256).hexdigest()


def webhook_bytes(invoice_id, amount, gateway_ref, provider="GCASH") -> bytes:
    return json.dumps({"gatewayRef": gateway_ref, "invoice_id": invoice_id, "amount": amount,
                       "provider": provider, "status": "SUCCESS"}, separators=(",", ":")).encode()


# ---- RabbitMQ management API: private "spy" queues to count events on the wire ----
def spy_queue(binding: str) -> str:
    name = "spy." + uuid.uuid4().hex[:10]
    httpx.put(f"{RABBIT}/queues/%2F/{name}", auth=RABBIT_AUTH,
              json={"durable": False, "auto_delete": False, "arguments": {}}).raise_for_status()
    httpx.post(f"{RABBIT}/bindings/%2F/e/yb.events/q/{name}", auth=RABBIT_AUTH,
               json={"routing_key": binding}).raise_for_status()
    return name


def spy_messages(name: str) -> list[dict]:
    r = httpx.post(f"{RABBIT}/queues/%2F/{name}/get", auth=RABBIT_AUTH,
                   json={"count": 1000, "ackmode": "ack_requeue_false", "encoding": "auto"})
    r.raise_for_status()
    return r.json()


def drop_queue(name: str) -> None:
    httpx.delete(f"{RABBIT}/queues/%2F/{name}", auth=RABBIT_AUTH)


def queue_depth(name: str) -> int:
    r = httpx.get(f"{RABBIT}/queues/%2F/{name}", auth=RABBIT_AUTH)
    r.raise_for_status()
    return r.json().get("messages", 0)


def rabbit_publish(routing_key: str, payload: dict, message_id: str) -> None:
    r = httpx.post(f"{RABBIT}/exchanges/%2F/yb.events/publish", auth=RABBIT_AUTH, json={
        "properties": {"message_id": message_id, "delivery_mode": 2, "content_type": "application/json"},
        "routing_key": routing_key, "payload": json.dumps(payload), "payload_encoding": "string"})
    r.raise_for_status()
    assert r.json()["routed"], "message was not routed to any queue"
