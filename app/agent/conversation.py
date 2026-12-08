"""The main conversation: the server picks its stretch, under one lease for all of it."""

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.agent import carry, writer
from app.config import settings
from app.db import get_pool

logger = logging.getLogger(__name__)

MAIN = "main"
LEASE_ID = uuid.UUID("6d61696e-0000-4000-8000-000000000000")
CLOSED_BY_GAP = "gap"
CLOSED_BY_FRESH = "fresh"


class StretchClosed(Exception):
    """An edit named a main stretch that is no longer the open one."""


@dataclass(frozen=True)
class Stretch:
    id: uuid.UUID
    created_at: datetime
    closed_at: datetime | None
    last_user_at: datetime | None
    closed_by: str | None = None


class PgStretchStore:
    async def is_main(self, session_id: uuid.UUID) -> bool:
        return bool(
            await get_pool().fetchval(
                "SELECT conversation = 'main' FROM sessions WHERE id = $1", session_id
            )
        )

    async def newest(self) -> Stretch | None:
        row = await get_pool().fetchrow(
            "SELECT id, created_at, closed_at, last_user_at, closed_by FROM sessions"
            " WHERE conversation = 'main' ORDER BY created_at DESC, id DESC LIMIT 1"
        )
        return Stretch(**dict(row)) if row is not None else None

    async def open(self, session_id: uuid.UUID) -> None:
        await get_pool().execute(
            "INSERT INTO sessions (id, session_type, conversation, last_user_at)"
            " VALUES ($1, 'chat', 'main', NOW())",
            session_id,
        )

    async def touch(self, session_id: uuid.UUID) -> None:
        await get_pool().execute(
            "UPDATE sessions SET last_user_at = NOW() WHERE id = $1", session_id
        )

    async def close(self, session_id: uuid.UUID, by: str) -> None:
        await get_pool().execute(
            "UPDATE sessions SET closed_at = NOW(), closed_by = $2"
            " WHERE id = $1 AND closed_at IS NULL",
            session_id,
            by,
        )

    async def set_carry(self, session_id: uuid.UUID, text: str | None) -> None:
        await get_pool().execute("UPDATE sessions SET carry = $2 WHERE id = $1", session_id, text)

    async def carry(self, session_id: uuid.UUID) -> str | None:
        return await get_pool().fetchval("SELECT carry FROM sessions WHERE id = $1", session_id)


store = PgStretchStore()


def lease(device: str | None, kind: str = writer.USER) -> writer.Lease:
    return writer.Lease(LEASE_ID, device, kind)


def is_open(stretch: Stretch, now: datetime) -> bool:
    if stretch.closed_at is not None:
        return False
    quiet = now - (stretch.last_user_at or stretch.created_at)
    return quiet <= timedelta(hours=settings.stretch_quiet_hours)


async def runs_in_main(session_id: str | None, session_type: str) -> bool:
    if not session_id:
        return session_type == "chat"
    return await store.is_main(uuid.UUID(session_id))


CLOSED_TEXT = "That part of the conversation is closed, so it can't be edited. Send a new message."


def _editable(newest: Stretch | None, session_id: uuid.UUID) -> bool:
    return newest is not None and newest.id == session_id and is_open(newest, datetime.now(UTC))


async def check_editable(session_id: uuid.UUID) -> None:
    if not _editable(await store.newest(), session_id):
        raise StretchClosed(CLOSED_TEXT)


async def stretch_for_turn(by_user: bool, edit_of: uuid.UUID | None = None) -> uuid.UUID:
    """Hold the main lease when calling this."""
    newest = await store.newest()
    if edit_of is not None and not _editable(newest, edit_of):
        raise StretchClosed(CLOSED_TEXT)
    if newest is not None and is_open(newest, datetime.now(UTC)):
        if by_user:
            await store.touch(newest.id)
        return newest.id
    if newest is not None and newest.closed_at is None:
        await store.close(newest.id, CLOSED_BY_GAP)
    stretch_id = uuid.uuid4()
    await store.open(stretch_id)
    if newest is not None:
        try:
            await carry.write(stretch_id)
        except Exception:
            logger.warning("Writing the carry for stretch %s failed", stretch_id, exc_info=True)
    return stretch_id


async def fresh_start(device: str | None) -> uuid.UUID | None:
    async with writer.hold(lease(device)):
        newest = await store.newest()
        if newest is None or newest.closed_at is not None:
            return None
        await store.close(newest.id, CLOSED_BY_FRESH)
        return newest.id


async def current() -> dict:
    newest = await store.newest()
    if newest is None:
        return {"session_id": None, "open": False}
    return {
        "session_id": str(newest.id),
        "open": is_open(newest, datetime.now(UTC)),
        "started_at": newest.created_at.isoformat(),
    }
