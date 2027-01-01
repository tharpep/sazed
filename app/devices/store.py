"""SQL for devices: presence, open sessions and sent commands (migrations 047, 051 and 061)."""

import json
import uuid
from typing import Any

from app.activity import live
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


_UPSERT_OPEN = """
    INSERT INTO open_sessions AS o
        (session_id, device_id, name, status, waiting_for, started_at, since, heard_at, open)
    VALUES ($1::text, $2, $3, $4::text, $5, $6,
        CASE WHEN $4::text = 'waiting'
             AND NOT EXISTS (SELECT 1 FROM agent_sessions a WHERE a.session_id = $1::text)
             THEN NOW() END,
        NOW(), TRUE)
    ON CONFLICT (session_id) DO UPDATE SET
        device_id = EXCLUDED.device_id,
        name = COALESCE(EXCLUDED.name, o.name),
        status = EXCLUDED.status,
        waiting_for = EXCLUDED.waiting_for,
        started_at = EXCLUDED.started_at,
        since = CASE WHEN o.status <> EXCLUDED.status OR NOT o.open THEN NOW() ELSE o.since END,
        heard_at = NOW(),
        open = TRUE,
        closed_at = NULL
"""


_OPEN_NOW = """
    SELECT session_id, device_id, name, status, waiting_for, started_at, open
    FROM open_sessions
    WHERE session_id = ANY($1::text[])
"""


def _changes(stored: Any, device_id: uuid.UUID, row: dict[str, Any]) -> bool:
    """Whether the upsert of `row` changes more than when the session was last listed."""
    if stored is None or not stored["open"] or stored["device_id"] != device_id:
        return True
    if row["name"] is not None and row["name"] != stored["name"]:
        return True
    return any(row[c] != stored[c] for c in ("status", "waiting_for", "started_at"))


async def set_open_sessions(
    device_id: uuid.UUID, conn_id: uuid.UUID, rows: list[dict[str, Any]]
) -> bool:
    """Replace the device's open sessions with `rows`; False when a newer socket owns the device."""
    rows = sorted(rows, key=lambda r: r["id"])
    async with get_pool().acquire() as conn, conn.transaction():
        found = await conn.fetchval(
            "UPDATE devices SET sessions_at = NOW(), last_seen_at = NOW()"
            " WHERE id = $1 AND conn_id = $2 RETURNING id",
            device_id,
            conn_id,
        )
        if found is None:
            return False
        stored = {r["session_id"]: r for r in await conn.fetch(_OPEN_NOW, [r["id"] for r in rows])}
        changed = [r["id"] for r in rows if _changes(stored.get(r["id"]), device_id, r)]
        await conn.executemany(
            _UPSERT_OPEN,
            [
                (
                    r["id"],
                    device_id,
                    r["name"],
                    r["status"],
                    r["waiting_for"],
                    r["started_at"],
                )
                for r in rows
            ],
        )
        closed = await conn.fetch(
            "UPDATE open_sessions SET open = FALSE, closed_at = NOW()"
            " WHERE device_id = $1 AND open AND session_id <> ALL($2::text[])"
            " RETURNING session_id",
            device_id,
            [r["id"] for r in rows],
        )
        changed += sorted(r["session_id"] for r in closed)
        if changed:
            await live.notify_sessions(conn, changed)
    return True


async def release(device_id: uuid.UUID, conn_id: uuid.UUID) -> None:
    await get_pool().execute(
        "UPDATE devices SET conn_id = NULL WHERE id = $1 AND conn_id = $2", device_id, conn_id
    )


async def get(device_id: uuid.UUID) -> dict[str, Any] | None:
    row = await get_pool().fetchrow(f"SELECT {_COLUMNS} FROM devices WHERE id = $1", device_id)
    return _row(row) if row else None


async def insert_command(
    device_id: uuid.UUID,
    action: str,
    args: dict[str, Any],
    requested_by: str,
    ttl_s: int,
    to_phone: bool = False,
) -> dict[str, Any]:
    row = await get_pool().fetchrow(
        """
        INSERT INTO device_commands
            (device_id, action, args, requested_by, expires_at, status, fallback)
        VALUES ($1, $2, $3::jsonb, $4, NOW() + make_interval(secs => $5),
            CASE WHEN $6 THEN 'expired' ELSE 'pending' END,
            CASE WHEN $6 THEN 'pushover' END)
        RETURNING id, status
        """,
        device_id,
        action,
        json.dumps(args),
        requested_by,
        ttl_s,
        to_phone,
    )
    return dict(row)


async def requeue_receives(device_id: uuid.UUID, conn_id: uuid.UUID) -> None:
    await get_pool().execute(
        """
        UPDATE device_commands c SET status = 'pending', sent_at = NULL
        FROM (SELECT id FROM devices WHERE id = $1 AND conn_id = $2 FOR SHARE) owner
        WHERE c.device_id = owner.id AND c.action = 'receive' AND c.status = 'sent'
            AND c.expires_at > NOW()
        """,
        device_id,
        conn_id,
    )


async def claim(device_id: uuid.UUID, conn_id: uuid.UUID) -> list[dict[str, Any]]:
    rows = await get_pool().fetch(
        """
        WITH owner AS (
            SELECT id FROM devices WHERE id = $1 AND conn_id = $2 FOR SHARE
        ), expired AS (
            UPDATE device_commands SET status = 'expired'
            WHERE device_id = $1 AND status = 'pending' AND expires_at <= NOW()
        ), claimed AS (
            UPDATE device_commands c SET status = 'sent', sent_at = NOW()
            FROM owner
            WHERE c.device_id = owner.id AND c.status = 'pending' AND c.expires_at > NOW()
            RETURNING c.id, c.action, c.args, c.expires_at, c.created_at
        )
        SELECT id, action, args, expires_at FROM claimed ORDER BY created_at, id
        """,
        device_id,
        conn_id,
    )
    return [dict(r) | {"args": json.loads(r["args"])} for r in rows]


async def finish(
    device_id: uuid.UUID, conn_id: uuid.UUID, command_id: uuid.UUID, ok: bool, error: str | None
) -> bool:
    found = await get_pool().fetchval(
        """
        UPDATE device_commands c
        SET status = CASE WHEN $4 THEN 'done' ELSE 'failed' END, done_at = NOW(),
            result = $5::jsonb
        FROM devices d
        WHERE c.id = $3 AND c.device_id = $1 AND c.status = 'sent'
            AND d.id = $1 AND d.conn_id = $2
        RETURNING c.id
        """,
        device_id,
        conn_id,
        command_id,
        ok,
        json.dumps({"ok": ok, "error": error}),
    )
    return found is not None


async def command_status(command_id: uuid.UUID) -> str | None:
    return await get_pool().fetchval("SELECT status FROM device_commands WHERE id = $1", command_id)


async def expire_for_fallback(command_id: uuid.UUID) -> bool:
    found = await get_pool().fetchval(
        "UPDATE device_commands SET status = 'expired', fallback = 'pushover'"
        " WHERE id = $1 AND status <> 'done' RETURNING id",
        command_id,
    )
    return found is not None
