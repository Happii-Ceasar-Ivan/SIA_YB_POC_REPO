"""TC-05 supplement: 200 availability requests at concurrency 20 from INSIDE the compose
network (no Docker Desktop host port proxy). Run:
  docker compose exec -T booking python - < scripts/availability_in_cluster.py
"""
import asyncio, random, time
from datetime import datetime, timedelta, timezone
from math import ceil
import httpx

PH = timezone(timedelta(hours=8))

def window():
    s = datetime(2026, 1, 1, tzinfo=PH) + timedelta(hours=random.randint(0, 24 * 358))
    return s.isoformat(), (s + timedelta(days=random.randint(1, 7))).isoformat()

async def main():
    async with httpx.AsyncClient(base_url="http://booking:8001", timeout=30) as c:
        for _ in range(10):
            s, e = window(); await c.get("/v1/vehicles/availability", params={"start": s, "end": e})
        sem, lat, errs = asyncio.Semaphore(20), [], 0
        async def one():
            nonlocal errs
            s, e = window()
            async with sem:
                t = time.perf_counter()
                r = await c.get("/v1/vehicles/availability", params={"start": s, "end": e})
                lat.append((time.perf_counter() - t) * 1000)
                errs += r.status_code != 200
        await asyncio.gather(*[one() for _ in range(200)])
    lat.sort(); p = lambda q: round(lat[ceil(q / 100 * len(lat)) - 1], 1)
    print(f"in-cluster n=200 c=20 p50={p(50)} p95={p(95)} p99={p(99)} max={round(lat[-1],1)} errors={errs}")

asyncio.run(main())
