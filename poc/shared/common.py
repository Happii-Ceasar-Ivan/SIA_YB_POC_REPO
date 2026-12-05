"""DB pool + problem+json helpers shared by all services."""
import asyncio
import logging
import os

import asyncpg
from fastapi.responses import JSONResponse

log = logging.getLogger("common")


async def create_pool(dsn: str | None = None, attempts: int = 30) -> asyncpg.Pool:
    dsn = dsn or os.environ["DATABASE_URL"]
    for i in range(attempts):
        try:
            return await asyncpg.create_pool(dsn, min_size=2, max_size=20)
        except Exception as exc:
            log.warning("DB connect failed (%s), retry %d", exc, i + 1)
            await asyncio.sleep(1)
    raise RuntimeError("could not connect to PostgreSQL")


def problem(status: int, title: str, detail: str = "", **extra) -> JSONResponse:
    """RFC 9457 problem details response."""
    body = {"type": "about:blank", "title": title, "status": status, "detail": detail, **extra}
    return JSONResponse(body, status_code=status, media_type="application/problem+json")
