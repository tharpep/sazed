"""Tests run without Postgres, so the guard proposal's advisory lock is a no-op here, and the
writer lease and the main conversation's stretches live in memory."""

import asyncio
import dataclasses
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from app import abilities
from app.abilities import classification
from app.agent import carry, conversation, tools, writer
from app.agent.context import FILER_ONLY_TOOLS
from app.agents import approvals
from app.learning import store
from app.record import store as record_store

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


def sensitive_names() -> set[str]:
    """The tools the ability files declare sensitive."""
    return {name for name, c in abilities.CLASSIFICATIONS.items() if c.sensitive}


def sensitive(monkeypatch, *names: str) -> None:
    """Make exactly these tools sensitive, and no others, in the classifications."""
    unknown = set(names) - set(abilities.CLASSIFICATIONS)
    assert not unknown, f"not classified tools: {sorted(unknown)}"
    for name, c in list(abilities.CLASSIFICATIONS.items()):
        monkeypatch.setitem(
            abilities.CLASSIFICATIONS, name, dataclasses.replace(c, sensitive=name in names)
        )


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "real_record: keep the real app.record.store instead of the in-memory fake"
    )


class MemoryRecord:
    """app.record.store over dicts, with the SQL's rules for rows, approvals and pending actions."""

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.approvals: dict[str, dict] = {}
        self.pending: dict[str, dict] = {}
        self.consumes: list[tuple] = []
        self.holds: list[str] = []
        self.settled: list[tuple[str, str]] = []
        self.taint_queries: list[str] = []

    def _add(self, ctx, tool: str, args: dict, c, decision, status: str, approval) -> int:
        self.rows.append(
            {
                "id": len(self.rows) + 1,
                "actor": ctx.actor,
                "session_id": ctx.session_id,
                "run_id": ctx.run_id,
                "interactive": ctx.interactive,
                "approval": approval,
                "ability": c.ability if c else None,
                "tool": tool,
                "args": args,
                "cls": c.cls if c else None,
                "outward": c.outward if c else None,
                "tainted": ctx.tainted,
                "decision": decision.verdict,
                "reason": decision.reason,
                "status": status,
                "result_summary": None,
            }
        )
        return self.rows[-1]["id"]

    async def open_row(self, ctx, tool: str, args: dict, c, decision) -> int:
        return self._add(ctx, tool, args, c, decision, "checked", ctx.approval)

    async def close_row(self, row_id: int, status: str, result_summary: str | None) -> None:
        self.rows[row_id - 1].update(status=status, result_summary=result_summary)

    async def hold(self, ctx, tool: str, args: dict, c, decision) -> record_store.HeldCall:
        payload = record_store.held_payload(ctx, tool, args, decision)
        for twin_id, twin in self.approvals.items():
            same_call = twin["payload"]["args"] == args or (
                tool == record_store.FILING_TOOL
                and twin["payload"]["args"].get("path") == args.get("path")
            )
            if (
                twin["kind"] == "held_action"
                and twin["status"] == "pending"
                and all(twin["payload"][k] == payload[k] for k in ("session_id", "tool"))
                and same_call
            ):
                return record_store.HeldCall(twin_id, is_new=False)
        approval_id = str(uuid.uuid4())
        self.approvals[approval_id] = {
            "kind": "held_action",
            "status": "pending",
            "consumed": False,
            "payload": payload,
        }
        self._add(ctx, tool, args, c, decision, "held", approval_id)
        self.holds.append(approval_id)
        return record_store.HeldCall(approval_id, is_new=True)

    async def consume_approval(
        self, approval: str, tool: str, args: dict, session_id: str | None, actor: str | None = None
    ) -> bool:
        self.consumes.append((approval, tool, args, session_id))
        try:
            uuid.UUID(approval)
        except ValueError:
            return False
        used = 0
        held = self.approvals.get(approval)
        if (
            held is not None
            and held["kind"] == "held_action"
            and held["status"] == "approved"
            and not held["consumed"]
            and held["payload"]["tool"] == tool
            and held["payload"]["args"] == args
            and held["payload"].get("session_id") == session_id
            and held["payload"].get("actor") == actor
        ):
            held["consumed"] = True
            used += 1
        parked = self.pending.get(approval)
        if (
            parked is not None
            and parked["status"] == "confirmed"
            and not parked["consumed"]
            and parked["tool_name"] == tool
            and parked["tool_input"] == args
            and parked["session_id"] == session_id
        ):
            parked["consumed"] = True
            used += 1
        return used == 1

    async def settle_held(self, approval_id: str, status: str) -> bool:
        self.settled.append((approval_id, status))
        for row in self.rows:
            if row["approval"] == approval_id and row["status"] == "held":
                row["status"] = status
                return True
        return False

    async def run_tainted(self, run_id: str, session_id: str | None = None) -> bool:
        self.taint_queries.append(run_id)
        first_row: dict[str, int] = {}
        for index, row in enumerate(self.rows):
            if session_id is not None and row["session_id"] == session_id and row["run_id"]:
                first_row.setdefault(row["run_id"], index)
        others = sorted((r for r in first_row if r != run_id), key=first_row.get, reverse=True)
        runs = {run_id, *others[:2]}
        return any(
            row["run_id"] in runs
            and row["status"] not in ("held", "denied", "expired")
            and getattr(classification(row["tool"]), "taints", False)
            for row in self.rows
        )

    async def held_tools(self, session_id: str) -> list[str]:
        return list(
            dict.fromkeys(
                a["payload"]["tool"]
                for a in self.approvals.values()
                if a["kind"] == "held_action"
                and a["status"] == "pending"
                and a["payload"]["session_id"] == session_id
            )
        )

    async def held_filing(self, path: str) -> str | None:
        for approval_id, a in self.approvals.items():
            payload = a["payload"]
            if (
                a["kind"] == "held_action"
                and a["status"] == "pending"
                and payload["tool"] in FILER_ONLY_TOOLS
                and payload["args"].get("path") == path
            ):
                return approval_id
        return None

    async def held_count(self, session_id: str) -> int:
        return sum(
            1
            for a in self.approvals.values()
            if a["kind"] == "held_action"
            and a["status"] == "pending"
            and a["payload"]["session_id"] == session_id
        )

    def seed_held(
        self,
        tool: str,
        args: dict,
        *,
        status: str = "approved",
        consumed: bool = False,
        actor: str = "chat",
        session_id: str | None = None,
    ) -> str:
        """Add a held_action approval for exactly this call and return its id."""
        approval_id = str(uuid.uuid4())
        self.approvals[approval_id] = {
            "kind": "held_action",
            "status": status,
            "consumed": consumed,
            "payload": {
                "tool": tool,
                "args": args,
                "args_hash": record_store.args_hash(args),
                "actor": actor,
                "session_id": session_id,
                "run_id": None,
                "interactive": True,
                "reason": "",
            },
        }
        return approval_id

    def seed_pending(
        self,
        tool: str,
        args: dict,
        session_id: str,
        *,
        status: str = "confirmed",
        consumed: bool = False,
        approval_id: str | None = None,
    ) -> str:
        """Add a pending_actions row for exactly this call and return its id."""
        approval_id = approval_id or str(uuid.uuid4())
        self.pending[approval_id] = {
            "status": status,
            "consumed": consumed,
            "tool_name": tool,
            "tool_input": args,
            "session_id": session_id,
        }
        return approval_id


@pytest.fixture(autouse=True)
def memory_record(request, monkeypatch):
    if request.node.get_closest_marker("real_record"):
        return None
    mem = MemoryRecord()
    monkeypatch.setattr(record_store, "open_row", mem.open_row)
    monkeypatch.setattr(record_store, "close_row", mem.close_row)
    held = ("hold", "consume_approval", "settle_held", "held_count", "held_tools", "run_tainted")
    for name in held:
        monkeypatch.setattr(record_store, name, getattr(mem, name))
    monkeypatch.setattr(record_store, "held_filing", mem.held_filing, raising=False)
    return mem


@pytest.fixture(autouse=True)
def held_pushes(monkeypatch) -> AsyncMock:
    """Every phone push a held action sends, captured; nothing reaches the gateway."""
    push = AsyncMock(return_value=True)
    monkeypatch.setattr(tools, "notify_simple", push)
    tools._push_tasks.clear()
    return push


@pytest.fixture
def recorded_rows(memory_record) -> list[dict]:
    assert memory_record is not None, "recorded_rows is unavailable under the real_record marker"
    return memory_record.rows


@pytest.fixture
def no_record_sweeps(monkeypatch) -> None:
    """The reaper's change-record steps do nothing, for tests of its other steps."""

    async def nothing(*args):
        return None

    monkeypatch.setattr(record_store, "sweep_interrupted", nothing)
    monkeypatch.setattr(approvals, "recover_stranded", nothing)
    monkeypatch.setattr(approvals, "expire_old", nothing)
