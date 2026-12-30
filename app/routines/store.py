"""Postgres access for routines (migration 059)."""

import json
import uuid
from collections.abc import Callable

from asyncpg import Connection, Record
from pydantic import TypeAdapter

from app.db import get_pool
from app.routines.dates import Rhythm, Routine

_RHYTHM = TypeAdapter(Rhythm)
_COLUMNS = "id, title, rhythm, last_done, next, gaps, prev, stopped"


def _routine(row: Record) -> Routine:
    return Routine(
        title=row["title"],
        rhythm=_RHYTHM.validate_json(row["rhythm"]),
        last_done=row["last_done"],
        next=row["next"],
        gaps=list(row["gaps"]),
        prev=json.loads(row["prev"]) if row["prev"] else None,
        stopped=row["stopped"],
    )


async def running() -> list[tuple[uuid.UUID, Routine]]:
    """Every routine that is not stopped, oldest first."""
    rows = await get_pool().fetch(
        f"SELECT {_COLUMNS} FROM routines WHERE NOT stopped ORDER BY created_at, id"
    )
    return [(row["id"], _routine(row)) for row in rows]


async def _save(conn: Connection, routine_id: uuid.UUID, routine: Routine) -> None:
    await conn.execute(
        "INSERT INTO routines (id, title, rhythm, last_done, next, gaps, prev, stopped)"
        " VALUES ($1, $2, $3::jsonb, $4, $5, $6, $7::jsonb, $8)"
        " ON CONFLICT (id) DO UPDATE SET title = EXCLUDED.title, rhythm = EXCLUDED.rhythm,"
        " last_done = EXCLUDED.last_done, next = EXCLUDED.next, gaps = EXCLUDED.gaps,"
        " prev = EXCLUDED.prev, stopped = EXCLUDED.stopped",
        routine_id,
        routine.title,
        routine.rhythm.model_dump_json(by_alias=True),
        routine.last_done,
        routine.next,
        routine.gaps,
        json.dumps(routine.prev) if routine.prev else None,
        routine.stopped,
    )


async def change(routine_id: uuid.UUID, to: Callable[[Routine | None], Routine]) -> None:
    """Replace one routine by what `to` makes of it, one change to a routine at a time."""
    async with get_pool().acquire() as conn, conn.transaction():
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, 59))", str(routine_id)
        )
        row = await conn.fetchrow(f"SELECT {_COLUMNS} FROM routines WHERE id = $1", routine_id)
        await _save(conn, routine_id, to(_routine(row) if row else None))
