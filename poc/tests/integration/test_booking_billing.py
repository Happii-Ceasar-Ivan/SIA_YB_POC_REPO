"""TC-01..TC-04 (H1) and TC-06..TC-08 (H3). Needs `docker compose up -d` running."""
import asyncio
import time
import uuid

import httpx
import pytest

from helpers import (BILLING, BOOKING, GATEWAY, drop_queue, free_window, new_key, psql,
                     reservation_body, sign, spy_messages, spy_queue, webhook_bytes)


def book(body, key=None):
    return httpx.post(f"{BOOKING}/v1/reservations", json=body,
                      headers={"Idempotency-Key": key or new_key()}, timeout=10)


def wait_for(pred, timeout=60.0, step=0.05):
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < timeout:
        if pred():
            return time.perf_counter() - t0
        time.sleep(step)
    return None


def test_tc01_single_booking_succeeds():
    v, s, e = free_window()
    r = book(reservation_body(v, s, e))
    assert r.status_code == 201, r.text
    data = r.json()
    assert data["status"] == "PENDING_PAYMENT" and data["invoice_id"]
    assert psql(f"SELECT count(*) FROM booking.reservations WHERE id = '{data['reservation_id']}'") == "1"


def test_tc02_fifty_concurrent_bookings_same_vehicle():
    v, s, e = free_window()
    body = reservation_body(v, s, e)

    async def run():
        async with httpx.AsyncClient(timeout=30, limits=httpx.Limits(max_connections=100)) as c:
            return await asyncio.gather(*[
                c.post(f"{BOOKING}/v1/reservations", json=body, headers={"Idempotency-Key": new_key()})
                for _ in range(50)])

    codes = [r.status_code for r in asyncio.run(run())]
    rows = psql(f"""SELECT count(*) FROM booking.reservations WHERE vehicle_id = {v}
                    AND tstzrange(start_at, end_at) && tstzrange('{s.isoformat()}', '{e.isoformat()}')""")
    print(f"TC-02 201={codes.count(201)} 409={codes.count(409)} other={len(codes) - codes.count(201) - codes.count(409)} rows={rows}")
    assert codes.count(201) == 1 and codes.count(409) == 49 and rows == "1"


def test_tc03_overlapping_range_rejected():
    v, s, e = free_window(days=3)  # D1..D4 exclusive end
    assert book(reservation_body(v, s, e)).status_code == 201
    from datetime import timedelta
    r = book(reservation_body(v, s + timedelta(days=1), e + timedelta(days=1)))  # D2..D5
    assert r.status_code == 409
    assert r.headers["content-type"].startswith("application/problem+json")
    assert r.json()["status"] == 409


def test_tc04_same_idempotency_key_replays():
    v, s, e = free_window()
    key = new_key()
    r1 = book(reservation_body(v, s, e), key)
    r2 = book(reservation_body(v, s, e), key)
    assert r1.status_code == r2.status_code == 201
    assert r1.json() == r2.json()
    assert r2.headers.get("Idempotent-Replay") == "true"
    rows = psql(f"SELECT count(*) FROM booking.reservations WHERE vehicle_id = {v} AND start_at = '{s.isoformat()}'")
    assert rows == "1"
    # same key, different body -> 422
    r3 = book(reservation_body(v, s, e, customer="someone-else"), key)
    assert r3.status_code == 422


def _new_invoice():
    v, s, e = free_window()
    r = book(reservation_body(v, s, e))
    assert r.status_code == 201, r.text
    return r.json()


def test_tc06_tc07_valid_webhook_then_duplicate():
    spy = spy_queue("billing.payment.confirmed")
    try:
        res = _new_invoice()
        ref = "GW-" + uuid.uuid4().hex
        t0 = time.perf_counter()
        g = httpx.post(f"{GATEWAY}/simulate/pay", timeout=10, json={
            "invoice_id": res["invoice_id"], "amount": res["amount"], "gatewayRef": ref, "mode": "valid"})
        assert g.status_code == 200 and g.json()["sent"][0]["status_code"] == 200, g.text
        confirmed = lambda: httpx.get(f"{BOOKING}/v1/reservations/{res['reservation_id']}").json()["status"] == "CONFIRMED"
        waited = wait_for(confirmed)
        total = time.perf_counter() - t0
        print(f"TC-06 webhook->reservation CONFIRMED in {total * 1000:.1f} ms")
        assert waited is not None and total < 60
        assert httpx.get(f"{BILLING}/v1/invoices/{res['invoice_id']}").json()["status"] == "PAID"

        # TC-07: same gatewayRef twice more (gateway retry)
        d = httpx.post(f"{GATEWAY}/simulate/pay", timeout=10, json={
            "invoice_id": res["invoice_id"], "amount": res["amount"], "gatewayRef": ref, "mode": "duplicate"})
        sent = d.json()["sent"]
        assert all(x["status_code"] == 200 and x["body"]["duplicate"] is True for x in sent), sent
        time.sleep(1.0)
        events = [m for m in spy_messages(spy) if ref in m["payload"]]
        pays = psql(f"SELECT count(*) FROM billing.payments WHERE gateway_ref = '{ref}'")
        print(f"TC-07 payment rows={pays} events={len(events)} duplicate responses={len(sent)}")
        assert pays == "1" and len(events) == 1
    finally:
        drop_queue(spy)


def test_tc08_invalid_signature_rejected():
    res = _new_invoice()
    g = httpx.post(f"{GATEWAY}/simulate/pay", timeout=10, json={
        "invoice_id": res["invoice_id"], "amount": res["amount"], "mode": "bad_signature"})
    assert g.json()["sent"][0]["status_code"] == 401
    # also: no header, and a tampered body signed for different content
    body = webhook_bytes(res["invoice_id"], res["amount"], "GW-" + uuid.uuid4().hex)
    assert httpx.post(f"{BILLING}/v1/webhooks/payments", content=body).status_code == 401
    tampered = body.replace(b'"amount":', b'"amount":1,"x":')
    assert httpx.post(f"{BILLING}/v1/webhooks/payments", content=tampered,
                      headers={"X-Signature": sign(body)}).status_code == 401
    inv = httpx.get(f"{BILLING}/v1/invoices/{res['invoice_id']}").json()
    assert inv["status"] == "PENDING" and inv["payments"] == []
    assert httpx.get(f"{BOOKING}/v1/reservations/{res['reservation_id']}").json()["status"] == "PENDING_PAYMENT"
