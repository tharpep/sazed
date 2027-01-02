"""Background sweep: file inbox notes and open due links every settings.notes_sweep_seconds."""

import asyncio
import logging

from app.config import settings
from app.notes.links import sweep_links, sweep_lists
from app.notes.service import sweep_once

logger = logging.getLogger(__name__)

_task: asyncio.Task | None = None


async def _loop() -> None:
    while True:
        await asyncio.sleep(max(60, settings.notes_sweep_seconds))
        try:
            result = await sweep_once()
            if result["filed"] or result["waiting"] or result["failed"]:
                logger.info(
                    "Notes sweep: %s filed, %s waiting, %s failed",
                    len(result["filed"]),
                    result["waiting"],
                    result["failed"],
                )
        except Exception:
            logger.exception("Notes sweep failed")
        try:
            opened = await sweep_links()
            if opened:
                logger.info("Notes sweep: %s saved links opened", opened)
        except Exception:
            logger.exception("Opening saved links failed")
        await sweep_lists()


async def start() -> None:
    global _task
    if settings.notes_sweep_seconds <= 0 or not settings.gateway_url:
        logger.info("Notes sweep disabled")
        return
    _task = asyncio.create_task(_loop())
    logger.info("Notes sweep started (every %ss)", max(60, settings.notes_sweep_seconds))


async def stop() -> None:
    if _task is not None:
        _task.cancel()
