"""SQL for devices and their presence (migration 047)."""

import json
import uuid
from typing import Any

from app.db import get_pool

_COLUMNS = (
    "id, name, kind, platform, version, actions, approved_at, state, conn_id, connected_at,"
    " last_seen_at, created_at, NOW() AS db_now"
)


def _row(record: Any) -> dict[str, Any]:
    row = dict(record)
    row["actions"] = json.loads(row["actions"])
    return row


async def insert(name: str, kind: str, platform: str, token_hash: str) -> uuid.UUID:
    return await get_pool().fetchval(
        "INSERT INTO devices (name, kind, platform, token_hash) VALUES ($1, $2, $3, $4)"
        " RETURNING id",
        name,
        kind,
        platform,
        token_hash,
    )


async def list_all() -> list[dict[str, Any]]:
    rows = await get_pool().fetch(f"SELECT {_COLUMNS} FROM devices ORDER BY name, created_at")
    return [_row(r) for r in rows]


async def approve(device_id: uuid.UUID) -> dict[str, Any] | None:
    row = await get_pool().fetchrow(
        "UPDATE devices SET approved_at = COALESCE(approved_at, NOW()) WHERE id = $1"
        f" RETURNING {_COLUMNS}",
        device_id,
    )
    return _row(row) if row else None


async def by_token_hash(token_hash: str) -> dict[str, Any] | None:
    row = await get_pool().fetchrow(
        "SELECT id, approved_at FROM devices WHERE token_hash = $1", token_hash
    )
    return dict(row) if row else None


async def hello(
    device_id: uuid.UUID, conn_id: uuid.UUID, platform: str, version: str, actions: list[str]
) -> None:
    await get_pool().execute(
        """
        UPDATE devices SET conn_id = $2, platform = $3, version = $4, actions = $5::jsonb,
            connected_at = NOW(), last_seen_at = NOW(), state = NULL
        WHERE id = $1
        """,
        device_id,
        conn_id,
        platform,
        version,
        json.dumps(actions),
    )


async def touch(device_id: uuid.UUID, conn_id: uuid.UUID) -> bool:
    found = await get_pool().fetchval(
        "UPDATE devices SET last_seen_at = NOW() WHERE id = $1 AND conn_id = $2 RETURNING id",
        device_id,
        conn_id,
    )
    return found is not None


async def set_state(device_id: uuid.UUID, conn_id: uuid.UUID, state: str) -> bool:
    found = await get_pool().fetchval(
        "UPDATE devices SET state = $3, last_seen_at = NOW() WHERE id = $1 AND conn_id = $2"
        " RETURNING id",
        device_id,
        conn_id,
        state,
    )
    return found is not None


async def release(device_id: uuid.UUID, conn_id: uuid.UUID) -> None:
    await get_pool().execute(
        "UPDATE devices SET conn_id = NULL WHERE id = $1 AND conn_id = $2", device_id, conn_id
    )
