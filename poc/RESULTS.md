# YB Rental POC: Results (Deliverable 5, Sections 9.6 / 9.7 input)

Date of runs: 2026-11-28. Every number below was measured on the stack in this folder; raw output is in `results/`. Each suite was run 3 times; latency figures are the **median of the three runs' p95**.

## Environment

| Item | Value |
|---|---|
| Host | Windows 11 Home 10.0.22631, AMD Ryzen 5 5500U (6 cores / 12 threads), 7.9 GB RAM, laptop on AC, other apps open (not an idle lab machine) |
| Runtime | Docker Desktop, engine 29.9.3, Compose 5.7.1, WSL 2 backend |
| Images | postgres:16-alpine (16.16), redis:7-alpine (7.4.12), rabbitmq:3-management-alpine (3.13.7), services on python:3.12-slim (3.12.16) |
| Services | FastAPI + uvicorn, 1 worker each (default); asyncpg, redis-py, aio-pika, httpx |
| Test client | Host Python 3.14.5, pytest + httpx, talking to services through Docker Desktop's published ports |
| Seed data | 60 vehicles over 3 branches; 3,000 confirmed reservations in 2026 on vehicles 11-60 |

## Hypotheses (table 9.6.1)

| Hyp. | Metric | Target | Measured (3 runs) | Result |
|---|---|---|---|---|
| H1 | Concurrent bookings accepted / rejected | 1 x 201, 49 x 409, 0 double bookings | 1 / 49 / 0 other, 1 DB row, in **6 of 6** races (3 pytest + 3 load-script runs) | **PASS** |
| H2 | p95 latency, availability endpoint (200 req, concurrency 20) | < 500 ms | Before: **median 857 ms**. After hot-path fix: **median 686 ms** (1 worker), 688 ms (4 workers). See "H2 remediation attempt" below | **FAIL** |
| H3 | Webhook processing, duplicate and signature handling | < 60 s; duplicate once; invalid 401 | Webhook to CONFIRMED in 0.565 / 0.562 / 0.576 s; duplicate gatewayRef: 1 payment row, 1 event, replies `duplicate: true`; bad / missing / tampered signature: 401, state unchanged | **PASS** |
| H4 | Retries, DLQ routing, messages lost | 3 retries, then DLQ; 0 lost | Poison message: attempts 0,1,2,3 (3 retries), in DLQ with `x-retry=3` after 1.31-1.56 s; consumer stopped while 100 events were published: 100/100 delivered after restart, 0 lost (recovery 2.9-4.1 s) | **PASS** |
| H5 | p95 latency, Booking to Billing call (200 sequential calls) | < 50 ms | p95 5.89 / 6.16 / 6.98 ms, **median 6.16 ms** (REST over keep-alive HTTP, not gRPC) | **PASS** |
| H6 | Unit test pass rate | 100% | 21 / 21 unit tests pass (TC-12 penalty, TC-13 PMS) | **PASS** |

## Test cases (table 9.6.2)

| TC | Status | Remarks |
|---|---|---|
| TC-01 | PASS | 201, `PENDING_PAYMENT`, invoice created in Billing, row in `booking.reservations`. |
| TC-02 | PASS | 6/6 races: exactly 1 x 201, 49 x 409, 1 row. Redis lock + PostgreSQL `EXCLUDE USING gist` constraint. |
| TC-03 | PASS | Range shifted by one day: 409 `application/problem+json`. |
| TC-04 | PASS | Same Idempotency-Key: identical 201 body, header `Idempotent-Replay: true`, 1 row. Same key with a different body: 422. |
| TC-05 | FAIL | After the remediation attempt: median p95 686 ms > 500 ms (see below). Original run: median p95 857 ms > 500 ms (host through Docker Desktop port proxy, 1 worker). Measured inside the compose network (`scripts/availability_in_cluster.py`, 1 worker): p95 573 / 164 / 175 ms, median 175 ms (first run straight after a container restart). The SQL itself runs in 2.4 ms (`EXPLAIN ANALYZE`); a single sequential request takes ~6 ms. The time goes to queueing in one Python process at concurrency 20, plus the Windows port proxy. |
| TC-06 | PASS | Reservation CONFIRMED 0.56-0.58 s after the gateway call (pytest polling, upper bound); `billing.payment.confirmed` seen on the wire. |
| TC-07 | PASS | Gateway sent the same signed webhook twice more: both 200 `duplicate: true`; 1 payment row; 1 `billing.payment.confirmed` event (counted with a private spy queue on the exchange). |
| TC-08 | PASS | Wrong-secret signature, missing header and tampered body all 401; invoice stays PENDING, reservation stays PENDING_PAYMENT. |
| TC-09 | PASS | Retried 3 times, then in `notification.dlq` with `x-retry=3`; never written to deliveries. |
| TC-10 | PASS | 100 published while consumer stopped, 100 delivered after restart, 0 lost. |
| TC-11 | PASS | p95 6.16 ms (median of 3); p99 below 8 ms. Measured inside Booking over a keep-alive connection; the Billing endpoint does one DB round trip. |
| TC-12 | PASS | 150 / 300 / 450 PHP per hour; partial hours round up (1.01 h = 2 h); 0 h = 0. |
| TC-13 | PASS | 27,999 OK; 28,000 WARNING; 29,999 WARNING; 30,000 DUE. |

## H2 remediation attempt (2026-11-28, same test definition)

Same method each time: 200 requests, concurrency 20, measured from the host, 3 runs, median of the p95s. Target unchanged (< 500 ms).

| Config | p95 per run (ms) | Median p95 | In-cluster p95 (ms, supplement) | Result |
|---|---|---|---|---|
| Before: 1 worker, original code | 911 / 857 / 744 | **857** | 573 / 164 / 175 | FAIL |
| Before: 4 workers, original code | 646 / 760 / 1108 | 760 | not measured | FAIL |
| After: 1 worker, hot-path fix (default config) | 903 / 686 / 678 | **686** | not measured | FAIL |
| After: 4 workers, hot-path fix | 597 / 688 / 696 | 688 | 150 / 157 / 145 | FAIL |

What changed:
- `booking/main.py` availability: the JSON is serialised directly instead of going through FastAPI's generic `jsonable_encoder` row by row. The response shape is unchanged.
- `docker-compose.yml`: `--no-access-log` on booking (no per-request log write).

What was not done, and why:
- A Redis availability cache. The test asks for a random window each time (any hour of 2026, 1-7 days), so an exact-range cache would almost never be hit by this test. Shaping the test to hit the cache would change the method. In production a cache would also have to be invalidated on `booking.created` / `booking.confirmed` / cancel. Even a stale "available" could not double-book: the `no_double_booking` EXCLUDE constraint still rejects any overlapping insert with 409.

Finding: host-side p50 stays at ~200 ms while in-cluster p50 is ~45-49 ms and one sequential request takes ~6 ms. Extra workers did not help from the host. So most of the remaining latency is between the Windows host and the containers: the Docker Desktop (WSL 2) port proxy, and the load client sharing the same 6-core laptop. The service itself meets the target inside the network (in-cluster p95 about 150 ms). This is an indication, not a PASS. H2 stays **FAIL** as defined. Re-measure on Linux or on the staging cluster in Phase 1.

H1 after the change: 9 of 9 more races gave 1 × 201 / 49 × 409 / 1 row (3 pytest runs plus 6 load-script runs). Full pytest: 29 of 29 in each of 3 runs (`results/pytest_3runs_after.txt`).

## Go / No-Go input (9.7)

H1, H3 and H4 (the critical hypotheses) pass. H2 fails as measured; H5 and H6 pass. Per the decision matrix this is a **Conditional Go**, provided H2 has a Phase 1 remediation plan. Suggested remediation, to be re-tested:

1. Run Booking with several worker processes / pods behind a load balancer (the POC laptop shares 12 threads with 7 containers and the load client).
2. Cache availability results per branch/date in Redis with short TTL, invalidated on `booking.created` / `booking.confirmed`.
3. Re-measure on Linux or in the managed Kubernetes staging cluster, where the Docker Desktop Windows port proxy is not in the path; the in-cluster median p95 here was 175 ms.

These are proposals, not measured results.

## Fixes made during testing (honest notes)

- TC-10 first failed because the RabbitMQ management API samples queue depth every ~5 s, so the test read a stale count (72 < 100) right after publishing. The test now polls until the count settles. No messages were lost in that run; the delivery check was the same.
- The load script first wrote `"pass": true` for TC-05/TC-11 regardless of latency. Fixed to use the targets; the `pass` flags in `results/load_*.json` were recomputed from the measured p95 values (marked with a `note` field). No measurement changed.

## Not covered / deviations

- Booking to Billing uses REST (HTTP/1.1 keep-alive), not gRPC. gRPC stays the production choice in D3/D4.
- Events are published after the DB commit, with no transactional outbox, so a crash between commit and publish could lose one event. Production should add an outbox.
- The webhook has no timestamp or replay window. Replay is blocked only by gatewayRef uniqueness.
- The optional SQLite to PostgreSQL migration was not built.
- k6/Locust were replaced by an asyncio + httpx script (`tests/load/run_load.py`).

## Raw evidence

- `results/pytest_3runs.txt`: 3 x full pytest (29 tests each, all passed).
- `results/load_summary_1worker.json`, `results/load_run_{1,2,3}_1worker.json`, `results/load_stdout.txt`: default configuration.
- `results/load_summary_4workers.json`, `results/load_run_{1,2,3}_4workers.json`, `results/load_stdout_4workers.txt`: `BOOKING_WORKERS=4`.
- `results/availability_in_cluster_1worker.txt`: in-network TC-05 supplement.
- After the H2 attempt: `results/load_summary_after_1worker.json` + `load_stdout_after_1worker.txt` (per-run JSON files for this config were overwritten by the next run; the per-run values are in the summary), `results/load_summary_after_4workers.json` + `load_run_{1,2,3}_after_4workers.json` + `load_stdout_after_4workers.txt`, `results/availability_in_cluster_after_4workers.txt`, `results/pytest_3runs_after.txt`.
