"""Postgres access for buzzes (migration 060)."""

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from asyncpg import Connection, Record

from app.buzzes.kinds import KindState
from app.db import get_pool


@asynccontextmanager
async def locked(*kinds: str) -> AsyncIterator[Connection]:
    """A transaction in which nothing else decides or changes these kinds."""
    async with get_pool().acquire() as conn, conn.transaction():
        for kind in sorted(set(kinds)):
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 60))", kind)
        yield conn


async def changed_kinds(conn: Connection | None = None) -> dict[str, Record]:
    rows = await (conn or get_pool()).fetch(
        'SELECT kind, "on", repeats, at_night, muted_at, changed_at FROM buzz_kinds'
    )
    return {row["kind"]: row for row in rows}


async def save_kind(conn: Connection, kind: KindState, at: datetime) -> None:
    await conn.execute(
        'INSERT INTO buzz_kinds (kind, "on", repeats, at_night, muted_at, changed_at)'
        " VALUES ($1, $2, $3, $4, $5, $6)"
        ' ON CONFLICT (kind) DO UPDATE SET "on" = EXCLUDED."on", repeats = EXCLUDED.repeats,'
        " at_night = EXCLUDED.at_night, muted_at = EXCLUDED.muted_at,"
        " changed_at = EXCLUDED.changed_at",
        kind.id,
        kind.on,
        kind.repeats,
        kind.at_night,
        kind.muted_at,
        at,
    )


async def find(buzz_id: uuid.UUID, conn: Connection | None = None) -> Record | None:
    return await (conn or get_pool()).fetchrow("SELECT * FROM buzzes WHERE id = $1", buzz_id)


async def since(at: datetime) -> list[Record]:
    """Every row last heard of at `at` or later, newest first."""
    return await get_pool().fetch(
        "SELECT * FROM buzzes WHERE last_at >= $1 ORDER BY last_at DESC, at DESC, id", at
    )


async def last_incident(conn: Connection, kind: str, subjects: list[str]) -> Record | None:
    return await conn.fetchrow(
        "SELECT state, at, level, buzzed_at FROM buzzes"
        " WHERE kind = $1 AND open_subjects && $2::text[] AND cleared_at IS NULL"
        " AND state IN ('buzzed', 'waiting') ORDER BY at DESC LIMIT 1",
        kind,
        subjects,
    )


async def newest_buzzed(
    conn: Connection, kind: str, changed_at: datetime | None, before: datetime, limit: int
) -> list[Record]:
    """The last few times this kind reached the phone; what went out at 07:00 together is one."""
    return await conn.fetch(
        "SELECT bool_or(opened_at IS NOT NULL OR cleared_at IS NOT NULL"
        " OR correction IS NOT NULL) AS dealt_with FROM buzzes"
        " WHERE kind = $1 AND buzzed_at <= $4"
        " AND ($2::timestamptz IS NULL OR buzzed_at >= $2)"
        " GROUP BY buzzed_at, CASE WHEN at = buzzed_at THEN id END"
        " ORDER BY buzzed_at DESC LIMIT $3",
        kind,
        changed_at,
        limit,
        before,
    )


async def fold_held(
    conn: Connection,
    kind: str,
    subjects: list[str],
    why: str,
    title: str,
    message: str,
    refs: dict[str, Any],
    url: str | None,
    at: datetime,
    after: datetime,
) -> uuid.UUID | None:
    """Count this repeat on the held row it matches, which then shows the newest one."""
    return await conn.fetchval(
        "UPDATE buzzes SET times = times + 1, last_at = $5, title = $4, message = $7,"
        " refs = $8::jsonb, url = $9 WHERE id = ("
        "SELECT id FROM buzzes WHERE kind = $1 AND state = 'held' AND why = $3"
        " AND cardinality(subjects) > 0 AND subjects @> $2::text[] AND subjects <@ $2::text[]"
        " AND cleared_at IS NULL"
        " AND last_at > $6 ORDER BY last_at DESC LIMIT 1) RETURNING id",
        kind,
        subjects,
        why,
        title,
        at,
        after,
        message,
        json.dumps(refs),
        url,
    )


async def insert(
    conn: Connection,
    buzz_id: uuid.UUID,
    at: datetime,
    kind: str,
    subjects: list[str],
    level: int | None,
    title: str,
    message: str,
    refs: dict[str, Any],
    url: str | None,
    state: str,
    why: str,
) -> None:
    await conn.execute(
        "INSERT INTO buzzes (id, at, last_at, kind, subjects, open_subjects, level, title,"
        " message, refs, url, state, why, buzzed_at)"
        " VALUES ($1, $2, $2, $3, $4, $4, $5, $6, $7, $8::jsonb, $9, $10, $11, $12)",
        buzz_id,
        at,
        kind,
        subjects,
        level,
        title,
        message,
        json.dumps(refs),
        url,
        state,
        why,
        at if state == "buzzed" else None,
    )


async def clear(conn: Connection, kinds: list[str], subject: str, at: datetime, why: str) -> int:
    """Take the subject off every open row of these kinds; how many that left with none."""
    rows = await conn.fetch(
        "UPDATE buzzes SET open_subjects = array_remove(open_subjects, $2),"
        " cleared_at = CASE WHEN cardinality(array_remove(open_subjects, $2)) = 0"
        " THEN $3::timestamptz END,"
        " state = CASE WHEN state = 'waiting' AND cardinality(array_remove(open_subjects, $2)) = 0"
        " THEN 'held' ELSE state END,"
        " why = CASE WHEN state = 'waiting' AND cardinality(array_remove(open_subjects, $2)) = 0"
        " THEN $4 ELSE why END"
        " WHERE kind = ANY($1::text[]) AND $2 = ANY(open_subjects) RETURNING cleared_at",
        kinds,
        subject,
        at,
        why,
    )
    return sum(row["cleared_at"] is not None for row in rows)


async def mark_opened(buzz_id: uuid.UUID, at: datetime) -> None:
    await get_pool().execute(
        "UPDATE buzzes SET opened_at = $2 WHERE id = $1 AND opened_at IS NULL", buzz_id, at
    )


async def mark_message_opened(buzz_id: uuid.UUID, sent_at: datetime | None, at: datetime) -> None:
    """Open this row and every row that waited and went out with it."""
    await get_pool().execute(
        "UPDATE buzzes SET opened_at = $3"
        " WHERE (id = $1 OR (buzzed_at = $2 AND at < buzzed_at)) AND opened_at IS NULL",
        buzz_id,
        sent_at,
        at,
    )


async def take_back(conn: Connection, buzz_id: uuid.UUID, state: str, why: str) -> None:
    await conn.execute(
        "UPDATE buzzes SET state = $2, buzzed_at = NULL, why = $3 WHERE id = $1",
        buzz_id,
        state,
        why,
    )


async def mark_seen(
    conn: Connection, buzz_id: uuid.UUID, at: datetime | None, correction: dict[str, Any] | None
) -> None:
    """Set or take back the mark that keeps one waiting row from buzzing."""
    await conn.execute(
        "UPDATE buzzes SET seen_at = $2, correction = $3::jsonb WHERE id = $1",
        buzz_id,
        at,
        json.dumps(correction) if correction else None,
    )


async def stamp(conn: Connection, kind: str, state: str, correction: dict[str, Any]) -> None:
    await conn.execute(
        "UPDATE buzzes SET correction = $3::jsonb WHERE kind = $1 AND state = $2",
        kind,
        state,
        json.dumps(correction),
    )


async def drop_corrections(conn: Connection, kind: str) -> None:
    """Forget the corrections that changed this kind; a waiting row keeps its own."""
    await conn.execute(
        "UPDATE buzzes SET correction = NULL"
        " WHERE kind = $1 AND correction IS NOT NULL AND NOT correction ? 'waiting'",
        kind,
    )


async def prune(before: datetime) -> None:
    await get_pool().execute("DELETE FROM buzzes WHERE last_at < $1", before)


async def hold_seen(why: str) -> None:
    await get_pool().execute(
        "UPDATE buzzes SET state = 'held', why = $1"
        " WHERE state = 'waiting' AND seen_at IS NOT NULL",
        why,
    )


async def hold_waiting(kind: str, why: str) -> None:
    await get_pool().execute(
        "UPDATE buzzes SET state = 'held', why = $2 WHERE state = 'waiting' AND kind = $1",
        kind,
        why,
    )


async def waiting_to_send() -> list[Record]:
    return await get_pool().fetch(
        "SELECT * FROM buzzes WHERE state = 'waiting' AND seen_at IS NULL ORDER BY at, id"
    )


async def mark_sent(sent: list[tuple[uuid.UUID, str]], at: datetime) -> None:
    """All of one message's rows at once, whatever was tapped or cleared while it went out."""
    await get_pool().execute(
        "UPDATE buzzes AS b SET state = 'buzzed', buzzed_at = $3, why = s.why, seen_at = NULL,"
        " correction = NULL FROM unnest($1::uuid[], $2::text[]) AS s (id, why)"
        " WHERE b.id = s.id AND b.buzzed_at IS NULL",
        [buzz_id for buzz_id, _ in sent],
        [why for _, why in sent],
        at,
    )


async def has_subject(subject: str) -> bool:
    return bool(
        await get_pool().fetchval(
            "SELECT EXISTS (SELECT 1 FROM buzzes WHERE $1 = ANY(subjects))", subject
        )
    )
