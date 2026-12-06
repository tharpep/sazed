"""Tests run without Postgres, so the guard proposal's advisory lock is a no-op here, and the
writer lease and the main conversation's stretches live in memory."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest

from app.agent import conversation, writer
from app.learning import store

REAL_CLASS_LOCK = store.class_lock


@asynccontextmanager
async def _no_lock(cls):
    yield


@pytest.fixture(autouse=True)
def no_guard_lock(monkeypatch):
    monkeypatch.setattr(store, "class_lock", _no_lock)


class MemoryLeaseStore:
    """conversation_leases as a dict, with the claim, renew and release rules of PgLeaseStore."""

    def __init__(self) -> None:
        self.rows: dict[uuid.UUID, dict] = {}

    @staticmethod
    def now() -> float:
        return asyncio.get_running_loop().time()

    async def claim(self, lease: writer.Lease) -> bool:
        row = self.rows.get(lease.session_id)
        if row is not None and row["expires_at"] >= self.now() and row["holder"] != lease.token:
            return False
        self.rows[lease.session_id] = {
            "holder": lease.token,
            "device": lease.device,
            "kind": lease.kind,
            "expires_at": self.now() + writer.LEASE_TTL_S,
        }
        return True

    async def renew(self, lease: writer.Lease) -> bool:
        row = self.rows.get(lease.session_id)
        if row is None or row["holder"] != lease.token:
            return False
        row["expires_at"] = self.now() + writer.LEASE_TTL_S
        return True

    async def release(self, lease: writer.Lease) -> None:
        row = self.rows.get(lease.session_id)
        if row is not None and row["holder"] == lease.token:
            del self.rows[lease.session_id]


@pytest.fixture(autouse=True)
def lease_store(monkeypatch):
    mem = MemoryLeaseStore()
    monkeypatch.setattr(writer, "store", mem)
    monkeypatch.setattr(writer, "_conversations", {})
    return mem


class MemoryStretchStore:
    """conversation.PgStretchStore over a dict; insertion order stands in for created_at."""

    def __init__(self) -> None:
        self.rows: dict[uuid.UUID, dict] = {}

    async def is_main(self, session_id: uuid.UUID) -> bool:
        row = self.rows.get(session_id)
        return row is not None and row["conversation"] == conversation.MAIN

    async def newest(self) -> conversation.Stretch | None:
        main = [(sid, r) for sid, r in self.rows.items() if r["conversation"] == conversation.MAIN]
        await asyncio.sleep(0)
        if not main:
            return None
        sid, row = main[-1]
        return conversation.Stretch(sid, row["created_at"], row["closed_at"], row["last_user_at"])

    async def open(self, session_id: uuid.UUID) -> None:
        now = datetime.now(UTC)
        self.rows[session_id] = {
            "session_type": "chat",
            "conversation": conversation.MAIN,
            "created_at": now,
            "closed_at": None,
            "closed_by": None,
            "last_user_at": now,
            "processed_at": None,
        }

    async def touch(self, session_id: uuid.UUID) -> None:
        if session_id in self.rows:
            self.rows[session_id]["last_user_at"] = datetime.now(UTC)

    async def close(self, session_id: uuid.UUID, by: str) -> None:
        row = self.rows.get(session_id)
        if row is not None and row["closed_at"] is None:
            row["closed_at"] = datetime.now(UTC)
            row["closed_by"] = by


@pytest.fixture(autouse=True)
def stretch_store(monkeypatch):
    mem = MemoryStretchStore()
    monkeypatch.setattr(conversation, "store", mem)
    return mem
