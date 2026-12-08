"""Idle sweeps: summarise quiet main stretches, then process idle chat sessions once."""

import asyncio
import logging

from app.agent.carry import SUMMARY_QUIET_MINUTES
from app.agent.loop import get_session
from app.agent.session import mark_processed, process_session, summarize_stretch
from app.config import settings
from app.db import get_pool

logger = logging.getLogger(__name__)

POLL_SECONDS = 600
BATCH_SIZE = 5  # sessions per tick, so a backfill spreads over a few ticks
_task: asyncio.Task | None = None


async def _due_sessions() -> list[dict]:
    rows = await get_pool().fetch(
        """
        SELECT id, created_at, last_activity FROM sessions
        WHERE session_type = 'chat'
          AND processed_at IS NULL
          AND message_count >= 2
          AND last_activity < NOW() - make_interval(hours => $1)
        ORDER BY last_activity
        LIMIT $2
        """,
        settings.idle_session_hours,
        BATCH_SIZE,
    )
    return [dict(r) for r in rows]


async def _due_summaries() -> list[dict]:
    rows = await get_pool().fetch(
        """
        SELECT s.id FROM sessions s JOIN messages m ON m.session_id = s.id
        WHERE s.conversation = 'main'
        GROUP BY s.id
        HAVING COUNT(*) >= 2
          AND COUNT(*) IS DISTINCT FROM s.summarized_count
          AND (s.closed_at IS NOT NULL
               OR MAX(m.timestamp) < NOW() - make_interval(mins => $1))
        ORDER BY s.created_at
        LIMIT $2
        """,
        SUMMARY_QUIET_MINUTES,
        BATCH_SIZE,
    )
    return [dict(r) for r in rows]


async def _summarise(row: dict) -> None:
    session_id = str(row["id"])
    messages = await get_session(session_id)
    summary = await summarize_stretch(messages, session_id=session_id)
    await get_pool().execute(
        "UPDATE sessions SET stretch_summary = $2, summarized_count = $3 WHERE id = $1",
        row["id"],
        summary,
        len(messages),
    )


async def _process(row: dict) -> None:
    session_id = str(row["id"])
    messages = await get_session(session_id)
    if not messages:
        # Nothing to learn from; stamp it so the sweep doesn't keep picking it up.
        await mark_processed(session_id)
        return
    result = await process_session(
        session_id,
        messages,
        session_dt=row["last_activity"],
        session_start=row["created_at"],
        session_type="chat",
    )
    await mark_processed(session_id)
    logger.info(
        "Processed idle session %s: %s fact(s), procedure=%s, kb=%s",
        session_id,
        result.get("facts_extracted"),
        result.get("procedure_proposed"),
        result.get("kb_ingested"),
    )


async def _loop() -> None:
    while True:
        try:
            for row in await _due_summaries():
                try:
                    await _summarise(row)
                except Exception:
                    logger.exception("Summarising stretch %s failed", row["id"])
        except Exception:
            logger.exception("Stretch summary sweep failed")
        try:
            for row in await _due_sessions():
                try:
                    await _process(row)
                except Exception:
                    # Left unstamped, so the next tick retries it.
                    logger.exception("Processing idle session %s failed", row["id"])
        except Exception:
            logger.exception("Idle-session sweep failed")
        await asyncio.sleep(POLL_SECONDS)


async def start() -> None:
    global _task
    if not settings.worker_key or not settings.database_url:
        logger.info("Idle-session processing disabled (not the homelab)")
        return
    _task = asyncio.create_task(_loop())
    logger.info(
        "Idle-session processing started (every %ss, idle %sh)",
        POLL_SECONDS,
        settings.idle_session_hours,
    )


async def stop() -> None:
    if _task is not None:
        _task.cancel()
