"""Load/latency runner: TC-02 (50 concurrent bookings), TC-05 (availability), TC-11 (inter-service call).
Usage: python tests/load/run_load.py --runs 3   (needs `docker compose up -d`)."""
import argparse
import asyncio
import json
import os
import platform
import random
import statistics
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from math import ceil
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integration"))
import httpx  # noqa: E402
from helpers import BOOKING, PH, free_window, new_key, psql, reservation_body  # noqa: E402

RESULTS = Path(__file__).resolve().parents[2] / "results"


def pct(sorted_vals, p):
    """Nearest-rank percentile."""
    if not sorted_vals:
        return None
    return round(sorted_vals[min(len(sorted_vals) - 1, max(0, ceil(p / 100 * len(sorted_vals)) - 1))], 2)


def stats(vals):
    s = sorted(vals)
    if not s:
        return {"n": 0, "p50_ms": None, "p95_ms": None, "p99_ms": None, "max_ms": None, "mean_ms": None}
    return {"n": len(s), "p50_ms": pct(s, 50), "p95_ms": pct(s, 95), "p99_ms": pct(s, 99),
            "max_ms": round(s[-1], 2), "mean_ms": round(sum(s) / len(s), 2)}


async def tc02(client):
    v, s, e = free_window()
    body = reservation_body(v, s, e)

    async def one():
        try:
            return (await client.post(f"{BOOKING}/v1/reservations", json=body,
                                      headers={"Idempotency-Key": new_key()})).status_code
        except httpx.HTTPError as ex:
            return f"error:{type(ex).__name__}"

    codes = await asyncio.gather(*[one() for _ in range(50)])
    rows = await asyncio.to_thread(psql, f"""SELECT count(*) FROM booking.reservations WHERE vehicle_id = {v}
        AND tstzrange(start_at, end_at) && tstzrange('{s.isoformat()}', '{e.isoformat()}')""")
    c201, c409 = codes.count(201), codes.count(409)
    return {"requests": 50, "201": c201, "409": c409, "other": 50 - c201 - c409, "db_rows": int(rows),
            "pass": c201 == 1 and c409 == 49 and rows == "1"}


async def tc05(client, total=200, conc=20, warmup=10):
    def window():
        start = datetime(2026, 1, 1, tzinfo=PH) + timedelta(hours=random.randint(0, 24 * 364))
        end = start + timedelta(days=random.randint(1, 7))
        return {"start": start.isoformat(), "end": end.isoformat()}

    for _ in range(warmup):
        await client.get(f"{BOOKING}/v1/vehicles/availability", params=window())
    sem = asyncio.Semaphore(conc)
    lat, errors = [], []

    async def one():
        async with sem:
            t0 = time.perf_counter()
            try:
                r = await client.get(f"{BOOKING}/v1/vehicles/availability", params=window())
                ms = (time.perf_counter() - t0) * 1000
                if r.status_code == 200:
                    lat.append(ms)
                else:
                    errors.append(r.status_code)
            except httpx.HTTPError as ex:
                errors.append(f"error:{type(ex).__name__}")

    await asyncio.gather(*[one() for _ in range(total)])
    return {**stats(lat), "requests": total, "concurrency": conc, "errors": len(errors),
            "error_detail": sorted({str(x) for x in errors}),
            "pass": (not errors) and stats(lat)["p95_ms"] < 500}  # H2 target: p95 < 500 ms


async def tc11(client):
    await client.post(f"{BOOKING}/internal/v1/bench/billing-call", params={"n": 20})
    r = await client.post(f"{BOOKING}/internal/v1/bench/billing-call", params={"n": 200})
    if r.status_code != 200:
        return {"error": f"status {r.status_code}", "pass": False}
    d = r.json()
    return {"n": d["n"], "p50_ms": d["p50_ms"], "p95_ms": d["p95_ms"], "p99_ms": d["p99_ms"],
            "max_ms": d["max_ms"], "mean_ms": d["mean_ms"], "pass": d["p95_ms"] < 50}  # H5 target: p95 < 50 ms


def environment():
    try:
        dv = subprocess.run(["docker", "version", "--format", "{{.Server.Version}}"],
                            capture_output=True, text=True, timeout=20).stdout.strip() or "unknown"
    except Exception as ex:  # noqa: BLE001
        dv = f"unavailable ({type(ex).__name__})"
    return {"platform": platform.platform(), "cpu_count": os.cpu_count(), "python": platform.python_version(),
            "docker_server_version": dv, "timestamp": datetime.now(timezone.utc).isoformat()}


async def one_run(i):
    async with httpx.AsyncClient(timeout=60, limits=httpx.Limits(max_connections=100)) as client:
        res = {"run": i}
        for name, fn in (("TC-02", tc02), ("TC-05", tc05), ("TC-11", tc11)):
            try:
                res[name] = await fn(client)
            except Exception as ex:  # noqa: BLE001
                res[name] = {"error": f"{type(ex).__name__}: {ex}", "pass": False}
        return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3)
    args = ap.parse_args()
    RESULTS.mkdir(parents=True, exist_ok=True)
    runs = []
    for i in range(1, args.runs + 1):
        r = asyncio.run(one_run(i))
        (RESULTS / f"load_run_{i}.json").write_text(json.dumps(r, indent=2))
        runs.append(r)

    def med(tc):
        v = [r[tc]["p95_ms"] for r in runs if r.get(tc, {}).get("p95_ms") is not None]
        return round(statistics.median(v), 2) if v else None

    summary = {"runs": runs, "median_p95_ms": {"TC-05": med("TC-05"), "TC-11": med("TC-11")},
               "tc02_per_run": [{k: r["TC-02"].get(k) for k in ("201", "409", "other", "db_rows", "pass")}
                                if "error" not in r["TC-02"] else r["TC-02"] for r in runs],
               "environment": environment()}
    (RESULTS / "load_summary.json").write_text(json.dumps(summary, indent=2))

    print(f"{'run':>3} | {'TC-02 201/409/oth/rows':<24} | {'TC-05 p50/p95/p99/max (err)':<34} | TC-11 p50/p95/p99/max")
    for r in runs:
        a, b, c = r["TC-02"], r["TC-05"], r["TC-11"]
        t2 = f"{a.get('201')}/{a.get('409')}/{a.get('other')}/{a.get('db_rows')}" if "error" not in a else "ERROR"
        t5 = (f"{b['p50_ms']}/{b['p95_ms']}/{b['p99_ms']}/{b['max_ms']} ({b['errors']})"
              if "error" not in b else "ERROR")
        t11 = f"{c['p50_ms']}/{c['p95_ms']}/{c['p99_ms']}/{c['max_ms']}" if "error" not in c else "ERROR"
        print(f"{r['run']:>3} | {t2:<24} | {t5:<34} | {t11}")
    print(f"median p95: TC-05={summary['median_p95_ms']['TC-05']} ms  TC-11={summary['median_p95_ms']['TC-11']} ms")
    print(f"results written to {RESULTS}")


if __name__ == "__main__":
    main()
