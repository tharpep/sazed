"""Postgres access for change_record (migration 050)."""

import json
import logging
import re
from typing import Any, Literal

from app.abilities import Classification
from app.agent.context import ToolContext
from app.db import get_pool

logger = logging.getLogger(__name__)

SUMMARY_CHARS = 300
_NUL_ESCAPE = re.compile(r"(?<!\\)((?:\\\\)*)\\u0000")


async def open_row(
    ctx: ToolContext, tool: str, args: dict[str, Any], c: Classification | None
) -> int:
    """Insert a 'checked' row for a call about to run and return its id."""
    return await get_pool().fetchval(
        "INSERT INTO change_record"
        " (actor, session_id, run_id, interactive, approval_id, tool, args, ability, class,"
        " outward, status)"
        " VALUES ($1, $2::uuid, $3, $4, $5, $6, $7::jsonb, $8, $9, $10, 'checked') RETURNING id",
        ctx.actor,
        ctx.session_id,
        ctx.run_id,
        ctx.interactive,
        ctx.approval,
        tool,
        _NUL_ESCAPE.sub(r"\1", json.dumps(args)),
        c.ability if c else None,
        c.cls if c else None,
        c.outward if c else None,
    )


async def close_row(
    row_id: int, status: Literal["done", "failed"], result_summary: str | None
) -> None:
    """Set a row's outcome; a failure is logged, since the tool already ran."""
    summary = None if result_summary is None else result_summary[:SUMMARY_CHARS]
    try:
        await get_pool().execute(
            "UPDATE change_record SET status = $2, result_summary = $3, finished_at = now()"
            " WHERE id = $1",
            row_id,
            status,
            summary,
        )
    except Exception:
        logger.warning("change_record row %s could not be closed", row_id, exc_info=True)
