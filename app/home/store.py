"""Postgres access for home_swaps (migration 058): the day's swaps of Home's priorities."""

import uuid
from datetime import date
from typing import Literal

from asyncpg import Record

from app.db import get_pool

_COLUMNS = "id, out_key, in_key, at"


async def day_swaps(day: date) -> list[Record]:
    """The day's swaps, oldest first."""
    return await get_pool().fetch(
        f"SELECT {_COLUMNS} FROM home_swaps WHERE day = $1 ORDER BY at, id", day
    )


async def add(day: date, out_key: str, in_key: str) -> Record:
    """Store a swap, or return the one the day already holds for this out_key."""
    # The no-op update is pinned by tests/db/test_home_swaps.py: DO NOTHING returns no row.
    return await get_pool().fetchrow(
        "INSERT INTO home_swaps (day, out_key, in_key) VALUES ($1, $2, $3)"
        " ON CONFLICT (day, out_key) DO UPDATE SET out_key = EXCLUDED.out_key"
        f" RETURNING {_COLUMNS}",
        day,
        out_key,
        in_key,
    )


async def undo(swap_id: uuid.UUID) -> Literal["undone", "older", "missing"]:
    """Delete a swap only while it is the newest of its day."""
    pool = get_pool()
    deleted = await pool.fetchval(
        "DELETE FROM home_swaps s WHERE s.id = $1 AND NOT EXISTS"
        " (SELECT 1 FROM home_swaps n WHERE n.day = s.day AND (n.at, n.id) > (s.at, s.id))"
        " RETURNING s.id",
        swap_id,
    )
    if deleted is not None:
        return "undone"
    found = await pool.fetchval("SELECT 1 FROM home_swaps WHERE id = $1", swap_id)
    return "missing" if found is None else "older"
