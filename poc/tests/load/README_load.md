# Load scripts
Run (stack up via `docker compose up -d`): `python tests/load/run_load.py --runs 3`
Needs `httpx`; uses `docker compose exec postgres` for DB counts. Outputs go to `results/`.
- `load_run_<i>.json`: one run. Keys `TC-02`, `TC-05`, `TC-11`.
- TC-02: 50 concurrent bookings on one vehicle/window. `201`/`409`/`other` = HTTP status counts (errors count as other); `db_rows` = overlapping rows in DB; `pass` = 1x201, 49x409, 1 row.
- TC-05: 200 availability GETs (random 2026 windows, concurrency 20, 10 warm-ups excluded). `p50/p95/p99/max/mean_ms` use nearest-rank on successful requests; `errors` = non-200 or failed requests.
- TC-11: Booking->Billing call latency, taken from `/internal/v1/bench/billing-call?n=200` (after a 20-call warm-up), measured inside Booking.
- `load_summary.json`: all runs, `median_p95_ms` per test across runs, `tc02_per_run` counts, and `environment` (OS, CPUs, Python, Docker server version, UTC timestamp).
- Failed requests are never hidden: they appear in `errors`/`other`/`error` fields.
