"""Tests run without Postgres, so the guard proposal's advisory lock is a no-op here, and the
writer lease lives in memory."""

import asyncio
import uuid
from contextlib import asynccontextmanager

import pytest

from app.agent import writer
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
