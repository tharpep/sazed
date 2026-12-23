"""Health check — public endpoint."""

import logging

from fastapi import APIRouter, Response

from app.config import settings
from app.db import get_pool

router = APIRouter(tags=["health"])
logger = logging.getLogger(__name__)

PING_STEP_SECONDS = 1.5


@router.get("/health")
async def health(response: Response):
    """Report service health, answering 503 when the configured database is unreachable."""
    if not settings.database_url:
        return {"status": "ok", "service": "sazed", "db": "not_configured"}

    try:
        async with get_pool().acquire(timeout=PING_STEP_SECONDS) as conn:
            await conn.fetchval("SELECT 1", timeout=PING_STEP_SECONDS)
        return {"status": "ok", "service": "sazed", "db": "ok"}
    except Exception:
        logger.exception("Health check: database ping failed")
        response.status_code = 503
        return {"status": "error", "service": "sazed", "db": "error"}
