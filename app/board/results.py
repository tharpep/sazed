"""What a finished card changed: a sentence, what to check, before and after (migration 068)."""

import json
import uuid
from collections.abc import Mapping
from typing import Any, Literal

import asyncpg

from app.board import names
from app.db import get_pool

When = Literal["before", "after"]

_COLUMNS = (
    "r.item_id, r.changed, r.checks, r.before IS NOT NULL AS has_before, "
    "r.after IS NOT NULL AS has_after, r.written_at, r.updated_at"
)


def shown(row: Mapping[str, Any]) -> dict[str, Any]:
    """The `result` every read answers with."""
    checks = row["checks"]
    version = int(row["updated_at"].timestamp() * 1000)
    path = f"/work/{row['item_id']}/pictures"
    return {
        "changed": row["changed"],
        "checks": json.loads(checks) if isinstance(checks, str) else checks,
        "before": f"{path}/before?v={version}" if row["has_before"] else None,
        "after": f"{path}/after?v={version}" if row["has_after"] else None,
        "at": (row["written_at"] or row["updated_at"]).isoformat(),
    }


async def write(conn: asyncpg.Connection, card: uuid.UUID, changed: str, checks: list[str]) -> None:
    """The card's sentence and checks, in the caller's transaction; pictures stay."""
    await conn.execute(
        """
        INSERT INTO card_results (item_id, changed, checks, written_at)
        VALUES ($1, $2, $3::jsonb, NOW())
        ON CONFLICT (item_id) DO UPDATE SET
            changed = EXCLUDED.changed, checks = EXCLUDED.checks,
            written_at = NOW(), updated_at = NOW()
        """,
        card,
        changed,
        json.dumps(checks),
    )


async def get(card: uuid.UUID) -> dict[str, Any] | None:
    row = await get_pool().fetchrow(
        f"SELECT {_COLUMNS} FROM card_results r WHERE r.item_id = $1", card
    )
    return shown(row) if row else None


async def put_picture(card: uuid.UUID, when: When, data: bytes) -> dict[str, Any] | None:
    """Keep one picture and answer the card's result; None when there is no such card."""
    column = {"before": "before", "after": "after"}[when]
    row = await get_pool().fetchrow(
        f"""
        INSERT INTO card_results AS r (item_id, {column})
        SELECT id, $2::bytea FROM backlog_items WHERE id = $1 FOR KEY SHARE
        ON CONFLICT (item_id) DO UPDATE SET {column} = EXCLUDED.{column}, updated_at = NOW()
        RETURNING {_COLUMNS}
        """,
        card,
        data,
    )
    return shown(row) if row else None


async def picture(card: uuid.UUID, when: When) -> bytes | None:
    column = {"before": "before", "after": "after"}[when]
    return await get_pool().fetchval(f"SELECT {column} FROM card_results WHERE item_id = $1", card)


async def listed(card_ids: list[str], hours: int) -> list[dict[str, Any]]:
    """The results of these cards, and of each card whose sentence was written in `hours`."""
    rows = await get_pool().fetch(
        f"""
        SELECT {_COLUMNS}, b.title, b.short, b.short_for, p.slug AS project,
               COALESCE(r.written_at > NOW() - make_interval(hours => $2)
                        AND b.status <> 'dismissed', FALSE) AS fresh
        FROM card_results r
        JOIN backlog_items b ON b.id = r.item_id
        LEFT JOIN workstreams w ON w.id = b.workstream_id
        LEFT JOIN projects p ON p.id = w.project_id
        WHERE r.item_id = ANY($1::uuid[])
           OR (r.written_at > NOW() - make_interval(hours => $2) AND b.status <> 'dismissed')
        """,
        card_ids,
        hours,
    )
    return [
        {
            "card": str(r["item_id"]),
            "title": r["title"],
            "short": names.shown(r),
            "project": r["project"],
            "written_at": r["written_at"],
            "fresh": r["fresh"],
            "result": shown(r),
        }
        for r in rows
    ]
