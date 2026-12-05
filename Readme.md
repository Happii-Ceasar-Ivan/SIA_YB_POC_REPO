# YB Rental microservices POC

Proof of concept for Deliverable 5, Section 9: hypotheses H1-H6, test cases TC-01..TC-13.
Measured results and pass/fail per test are in [RESULTS.md](RESULTS.md) (not copied here).
Host: Windows 11, Docker Desktop. All commands run from the `poc\` folder in PowerShell.

## Architecture

| Container    | Host port    | Role                                                        |
|--------------|--------------|-------------------------------------------------------------|
| booking      | 8001         | Reservations, availability, demo page (`/demo`)             |
| billing      | 8002         | Invoices, payment webhook (HMAC), publishes payment events  |
| mock-gateway | 8003         | Fake payment provider, signs and sends webhooks             |
| notification | 8004         | Consumes all booking/billing events, retry + DLQ            |
| postgres     | 5432         | One DB `yb` (user/pass `yb`), schemas booking/billing/notification |
| redis        | 6379         | Per-vehicle lock                                            |
| rabbitmq     | 5672 / 15672 | Broker / management UI (guest/guest)                        |

```
Client --POST /v1/reservations--> Booking
   Booking --SET lock:vehicle:{id} NX--> Redis      (serialises contenders)
   Booking --INSERT--> Postgres (EXCLUDE no_double_booking = the real guarantee)
   Booking --REST POST /internal/v1/invoices--> Billing --> billing.invoices
   Booking --booking.created--> [yb.events topic exchange]

mock-gateway --POST /v1/webhooks/payments (X-Signature: HMAC-SHA256)--> Billing
   Billing: payments.gateway_ref UNIQUE, invoice -> PAID
   Billing --billing.payment.confirmed--> [yb.events]

[yb.events] --billing.payment.confirmed--> booking.payment.q --> Booking
                                           (reservation -> CONFIRMED, publishes booking.confirmed)
[yb.events] --booking.# , billing.#-------> notification.q --> Notification (notification.deliveries)
      on error: republish to notification.q with header x-retry (max 3, 0.2 s apart),
      then to notification.dlq with x-error; each failure row in notification.failures
```

## Run

```powershell
docker compose up -d --build
docker compose ps          # wait until all services show "healthy"
```

Open http://localhost:8001/demo. RabbitMQ UI: http://localhost:15672 (guest/guest).

Optional, more Booking worker processes (default 1):

```powershell
$env:BOOKING_WORKERS = 4; docker compose up -d --build
```

Stop and reset:

```powershell
docker compose down -v     # removes volumes: all data is wiped, db/init.sql re-seeds on next up
```

Seed data: 60 vehicles (3 branches x 20), about 3,000 reservations on vehicles 11..60 in 2026.
Vehicles 1..10 are always free and are used by the tests.

## Disk note

C: is nearly full on the dev laptop and Docker's data root is on D:. When creating the host
virtual environment, keep pip cache and temp files inside the project:

```powershell
New-Item -ItemType Directory -Force .cache\pip, .cache\tmp | Out-Null
$env:PIP_CACHE_DIR = "$PWD\.cache\pip"
$env:TEMP = "$PWD\.cache\tmp"; $env:TMP = "$PWD\.cache\tmp"
python -m venv .venv
.venv\Scripts\python -m pip install pytest httpx
```

## Tests

```powershell
.venv\Scripts\python -m pytest tests -q -s
```

- Unit (TC-12, TC-13): `tests\unit`, no Docker needed.
- Integration (TC-01..04, 06..10): `tests\integration`, need the stack up. TC-10 stops and starts
  the notification container, so do not run it while someone else uses the stack.
- Integration tests call `docker compose exec postgres psql` and the RabbitMQ management API.

Load tests (TC-02, TC-05, TC-11), outputs go to `results\` (see `tests\load\README_load.md`):

```powershell
.venv\Scripts\python tests\load\run_load.py --runs 3
```

TC-05 from inside the compose network (no Docker Desktop port proxy):

```powershell
Get-Content scripts\availability_in_cluster.py -Raw | docker compose exec -T booking python -
```

## API reference

Errors use `application/problem+json` (`type/title/status/detail`, plus extra fields).
Timestamps need a timezone offset.

### Booking (8001)

`POST /v1/reservations` (header `Idempotency-Key` required, else 400)

```powershell
curl.exe -X POST http://localhost:8001/v1/reservations -H "Content-Type: application/json" `
  -H "Idempotency-Key: demo-1" `
  -d '{"vehicle_id":1,"customer_id":"c1","start":"2030-01-01T08:00:00+08:00","end":"2030-01-04T08:00:00+08:00"}'
```

201: `{"reservation_id":"<uuid>","status":"PENDING_PAYMENT","amount":7500.0,"vehicle_id":1,"start":"...","end":"...","invoice_id":"<uuid>"}`
plus header `X-Billing-Latency-Ms`. `amount` = daily_rate x days (rounded up, min 1).
- Same key and same body: stored response replayed with header `Idempotent-Replay: true`.
- Same key, different body: 422. Unknown `vehicle_id`: 404.
- Overlap with an active reservation: 409 `{"title":"Vehicle already booked","status":409,"vehicle_id":1,"lock_used":true,...}`.
- If Billing is down the reservation is still created with `"invoice_id": null`.

`GET /v1/vehicles/availability?start=...&end=...[&branch=Makati][&vehicle_class=FAMILY_SUV]`
-> `{"start","end","count":N,"vehicles":[{"id","plate","vehicle_class","branch","daily_rate"}]}`; 400 if range invalid.
Classes: `ECONOMY_SEDAN`, `FAMILY_SUV`, `PREMIUM_VAN`.

`GET /v1/reservations/{id}` -> `{"id","vehicle_id","customer_id","start_at","end_at","status","amount","created_at"}` or 404.
Status becomes `CONFIRMED` after the payment event is consumed.

`POST /internal/v1/bench/billing-call?n=200` (n 1..2000)
-> `{"n":200,"p50_ms":..,"p95_ms":..,"p99_ms":..,"max_ms":..,"mean_ms":..}` (n sequential GETs to Billing `/internal/v1/ping`).

`GET /health`, `GET /demo`.

### Billing (8002)

- `POST /internal/v1/invoices` body `{"reservation_id":"<uuid>","amount":7500}` -> 201 `{"invoice_id","reservation_id","amount","status":"PENDING"}` (one invoice per reservation, repeat call returns the same one).
- `GET /v1/invoices/{id}` -> `{"invoice_id","reservation_id","amount","status","paid_at","payments":[{"gateway_ref","amount","provider","received_at"}]}`.
- `GET /internal/v1/ping`, `GET /health`.
- `POST /v1/webhooks/payments`: header `X-Signature` = hex HMAC-SHA256 of the raw body with `WEBHOOK_SECRET`.
  Body: `{"gatewayRef":"GW-1","invoice_id":"<uuid>","amount":7500,"provider":"GCASH","status":"SUCCESS"}`.

| Result | Response |
|--------|----------|
| first valid delivery | 200 `{"accepted":true,"duplicate":false,"gatewayRef":"GW-1","invoice_status":"PAID"}` |
| same `gatewayRef` again | 200 `{"accepted":true,"duplicate":true,...}` (no second event) |
| other `gatewayRef`, invoice already PAID | 200 `{"accepted":true,"already_paid":true,...}` |
| missing or wrong signature | 401 |
| invalid body | 400 |
| unknown invoice | 404 |
| amount differs from invoice | 422 (payment row kept, invoice stays PENDING) |
| `status` other than SUCCESS | 200 `{"accepted":true,"ignored":"status ..."}` |

Sign a webhook in Python (sign the exact bytes you send):

```python
import hmac, hashlib, json, httpx
secret = b"poc-webhook-secret-change-me"
body = json.dumps({"gatewayRef": "GW-1", "invoice_id": INVOICE_ID, "amount": 7500,
                   "provider": "GCASH", "status": "SUCCESS"}, separators=(",", ":")).encode()
sig = hmac.new(secret, body, hashlib.sha256).hexdigest()
httpx.post("http://localhost:8002/v1/webhooks/payments", content=body,
           headers={"Content-Type": "application/json", "X-Signature": sig})
```

### Mock gateway (8003)

`POST /simulate/pay` body `{"invoice_id":"<uuid>","amount":7500,"gatewayRef":null,"provider":"GCASH","mode":"valid"}`
(`provider`: `GCASH` or `CARD`; `gatewayRef` optional, generated as `GW-<hex>`).
- `mode: valid`: one correctly signed webhook.
- `mode: bad_signature`: signed with a wrong secret, Billing returns 401.
- `mode: duplicate`: the same signed body sent twice, second is a duplicate.

Response: `{"gatewayRef":"GW-...","sent":[{"status_code":200,"body":{...},"elapsed_ms":12.3}]}`.

### Notification (8004)

- `GET /v1/stats` -> `{"delivered","failed_attempts","dlq_depth","queue_depth"}`.
- `GET /v1/notifications?limit=20` -> latest deliveries `[{"id","message_id","routing_key","payload","delivered_at"}]`.
- `GET /v1/failures?message_id=X` -> failed attempts for one message `[{"attempt","error",...}]`.
- `POST /internal/v1/test/publish` body `{"routing_key":"booking.created","payload":{...},"message_id":"m1"}` -> `{"message_id":"m1"}`.
  A payload with `"poison": true` always fails: 1 try + 3 retries, then it lands in `notification.dlq`.

## Data (`db/init.sql`)

| Schema | Table | Notes |
|--------|-------|-------|
| booking | vehicles | plate UNIQUE, class CHECK, branch, daily_rate, odometer_km |
| booking | reservations | status `PENDING_PAYMENT`/`CONFIRMED`/`CANCELLED`; `CHECK end_at > start_at` |
| booking | idempotency_keys | key PK, request_hash, stored response status/body |
| billing | invoices | `reservation_id` UNIQUE, status `PENDING`/`PAID`, paid_at |
| billing | payments | `gateway_ref` UNIQUE, FK invoice, provider, amount |
| notification | deliveries | `message_id` UNIQUE (consumer idempotency), routing_key, payload jsonb |
| notification | failures | message_id, attempt, error |

Key constraints:
- `no_double_booking`: `EXCLUDE USING gist (vehicle_id WITH =, tstzrange(start_at,end_at,'[)') WITH &&) WHERE (status <> 'CANCELLED')` (needs `btree_gist`).
- `payments.gateway_ref UNIQUE`: webhook idempotency.
- `idempotency_keys.key` primary key: request idempotency.
- `deliveries.message_id UNIQUE`: duplicate event deliveries are ignored.

Query the DB: `docker compose exec postgres psql -U yb -d yb`.

## Known limitations

- Booking -> Billing uses REST, not gRPC. TC-11 measures REST over a keep-alive connection as a stand-in.
- Events are published after the DB commit, without a transactional outbox. A crash between commit and publish loses the event.
- `WEBHOOK_SECRET` is a dev value in `docker-compose.yml` (and hard-coded in `tests\integration\helpers.py`).
- No authentication or authorization on internal endpoints (`/internal/...`) or any other endpoint; CORS is open.
- The `/demo` race test is limited by the browser's ~6 connections per host, so it does not produce 50 truly concurrent requests. Use the load script for TC-02.
- One Postgres instance with separate schemas, not separate databases per service.
- No SQLite migration was built or tested.
