"""The approvals table: things waiting on Pryce (migration 009)."""

import asyncio
import json
import logging
import uuid
from typing import Any, Literal

from app.agent import tools
from app.agent.context import ToolContext
from app.automations import store as run_store
from app.db import get_pool
from app.record import store as record_store

logger = logging.getLogger(__name__)


def _row(rec) -> dict[str, Any]:
    row = dict(rec)
    if isinstance(row.get("payload"), str):
        row["payload"] = json.loads(row["payload"])
    return row


def _listed(rec) -> dict[str, Any]:
    """A listed row; a held action also says which tool, who asked, why it paused and its args."""
    row = _row(rec)
    payload = row.pop("payload", None)
    if payload:
        row |= {k: payload.get(k) for k in ("tool", "actor", "reason", "args")}
    return row


async def create(kind: str, title: str, requested_by: str, payload: dict[str, Any]) -> uuid.UUID:
    return await get_pool().fetchval(
        "INSERT INTO approvals (kind, title, requested_by, payload) "
        "VALUES ($1, $2, $3, $4::jsonb) RETURNING id",
        kind,
        title[:500],
        requested_by,
        json.dumps(payload),
    )


async def list_approvals(status: str = "pending", limit: int = 50) -> list[dict[str, Any]]:
    await expire_old()
    rows = await get_pool().fetch(
        "SELECT id, kind, title, requested_by, status, created_at, expires_at, decided_at,"
        " CASE WHEN kind = 'held_action' THEN payload END AS payload "
        "FROM approvals WHERE status = $1 ORDER BY created_at DESC LIMIT $2",
        status,
        limit,
    )
    return [_listed(r) for r in rows]


async def decide(approval_id: uuid.UUID, verdict: str) -> dict[str, Any] | None:
    """Approve or deny a pending, unexpired approval. Returns the row, or None if it can't be."""
    await expire_old()
    rec = await get_pool().fetchrow(
        "UPDATE approvals SET status = $2, decided_at = NOW() "
        "WHERE id = $1 AND status = 'pending' RETURNING *",
        approval_id,
        verdict,
    )
    return _row(rec) if rec else None


async def end_held(row: dict[str, Any], status: Literal["denied", "expired"]) -> None:
    """Record a held action as denied or expired, and settle its automation run."""
    await record_store.settle_held(str(row["id"]), status)
    if row["payload"]["actor"] == "automation":
        await run_store.settle_held_run(row["payload"]["session_id"])


async def reopen(approval_id: uuid.UUID) -> bool:
    """Put an approved approval nobody has used back to pending; False when it cannot be."""
    moved = await get_pool().fetchval(
        "UPDATE approvals SET status = 'pending', decided_at = NULL"
        " WHERE id = $1 AND status = 'approved' AND consumed_at IS NULL RETURNING id",
        approval_id,
    )
    return moved is not None


async def expire_old() -> None:
    rows = await get_pool().fetch(
        "UPDATE approvals SET status = 'expired', decided_at = NOW() "
        "WHERE status = 'pending' AND expires_at < NOW() RETURNING id, kind, payload"
    )
    for rec in rows:
        if rec["kind"] != "held_action":
            continue
        try:
            await end_held(_row(rec), "expired")
        except Exception:
            logger.exception("held action %s could not be settled as expired", rec["id"])


async def recover_stranded(grace_s: int) -> None:
    """Put approved held actions that nothing consumed within the grace back to pending."""
    rows = await get_pool().fetch(
        "UPDATE approvals SET status = 'pending', decided_at = NULL"
        " WHERE kind = 'held_action' AND status = 'approved' AND consumed_at IS NULL"
        " AND decided_at < now() - make_interval(secs => $1) RETURNING id, payload",
        float(grace_s),
    )
    for rec in rows:
        try:
            await record_store.reopen_held(str(rec["id"]))
            payload = _row(rec)["payload"]
            if payload["actor"] != "automation":
                ctx = ToolContext(
                    payload["actor"],
                    payload["session_id"],
                    payload["run_id"],
                    payload["interactive"],
                    undo_of=payload.get("undo_of"),
                )
                task = asyncio.create_task(tools._push_held(payload["tool"], ctx))
                tools._push_tasks.add(task)
                task.add_done_callback(tools._push_tasks.discard)
        except Exception:
            logger.exception("approval %s could not be fully recovered", rec["id"])
