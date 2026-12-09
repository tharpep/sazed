"""Tests run without Postgres, so the guard proposal's advisory lock is a no-op here, and the
writer lease and the main conversation's stretches live in memory."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest

from app.agent import carry, conversation, writer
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
        self.carry_writes: list[tuple[uuid.UUID, str | None]] = []

    async def is_main(self, session_id: uuid.UUID) -> bool:
        row = self.rows.get(session_id)
        return row is not None and row["conversation"] == conversation.MAIN

    async def newest(self) -> conversation.Stretch | None:
        main = [(sid, r) for sid, r in self.rows.items() if r["conversation"] == conversation.MAIN]
        await asyncio.sleep(0)
        if not main:
            return None
        sid, row = main[-1]
        return conversation.Stretch(
            sid, row["created_at"], row["closed_at"], row["last_user_at"], row["closed_by"]
        )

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
            "carry": None,
        }

    async def touch(self, session_id: uuid.UUID) -> None:
        if session_id in self.rows:
            self.rows[session_id]["last_user_at"] = datetime.now(UTC)

    async def close(self, session_id: uuid.UUID, by: str) -> None:
        row = self.rows.get(session_id)
        if row is not None and row["closed_at"] is None:
            row["closed_at"] = datetime.now(UTC)
            row["closed_by"] = by

    async def set_carry(self, session_id: uuid.UUID, text: str | None) -> None:
        self.carry_writes.append((session_id, text))
        self.rows[session_id]["carry"] = text

    async def carry(self, session_id: uuid.UUID) -> str | None:
        row = self.rows.get(session_id)
        return None if row is None else row.get("carry")


@pytest.fixture(autouse=True)
def stretch_store(monkeypatch):
    mem = MemoryStretchStore()
    monkeypatch.setattr(conversation, "store", mem)
    return mem


class MemoryStretchSource:
    """carry.source over a list of past stretches, newest first, with the calls it saw."""

    def __init__(self) -> None:
        self.stretches: list[carry.PastStretch] = []
        self.calls: list[tuple[uuid.UUID, int]] = []

    async def past(self, before: uuid.UUID, limit: int) -> list[carry.PastStretch]:
        self.calls.append((before, limit))
        return self.stretches[:limit]


@pytest.fixture(autouse=True)
def carry_source(monkeypatch):
    mem = MemoryStretchSource()
    monkeypatch.setattr(carry, "source", mem)
    return mem


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "real_record: keep the real app.record.store instead of the in-memory fake"
    )


class MemoryRecord:
    """app.record.store over a list: open_row inserts as 'checked', close_row sets the outcome."""

    def __init__(self) -> None:
        self.rows: list[dict] = []

    async def open_row(self, ctx, tool: str, args: dict, c) -> int:
        self.rows.append(
            {
                "id": len(self.rows) + 1,
                "actor": ctx.actor,
                "session_id": ctx.session_id,
                "run_id": ctx.run_id,
                "interactive": ctx.interactive,
                "approval": ctx.approval,
                "ability": c.ability if c else None,
                "tool": tool,
                "args": args,
                "cls": c.cls if c else None,
                "outward": c.outward if c else None,
                "status": "checked",
                "result_summary": None,
            }
        )
        return self.rows[-1]["id"]

    async def close_row(self, row_id: int, status: str, result_summary: str | None) -> None:
        self.rows[row_id - 1].update(status=status, result_summary=result_summary)


@pytest.fixture(autouse=True)
def memory_record(request, monkeypatch):
    if request.node.get_closest_marker("real_record"):
        return None
    from app.record import store

    mem = MemoryRecord()
    monkeypatch.setattr(store, "open_row", mem.open_row)
    monkeypatch.setattr(store, "close_row", mem.close_row)
    return mem


@pytest.fixture
def recorded_rows(memory_record) -> list[dict]:
    assert memory_record is not None, "recorded_rows is unavailable under the real_record marker"
    return memory_record.rows
