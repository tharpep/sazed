"""Card c0209fa4, slice 1: a call that runs through execute_tool leaves a change_record row."""

import asyncio
import json
import logging
import re
import uuid
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app import db
from app.agent import loop, think_loop, tools
from app.agent.client import tool_sig
from app.agent.context import ToolContext
from app.config import settings
from app.policy import Decision
from app.record import store
from tests.test_conversational_cards import FakeClient, FakePool

SID = uuid.UUID("dddddddd-dddd-dddd-dddd-dddddddddddd")
MIGRATION = Path(__file__).parent.parent / "app" / "migrations" / "050_change_record.sql"

CHAT = ToolContext(actor="chat", session_id=str(SID), run_id=None, interactive=True)
EVENT = {"summary": "Lunch", "start": "2026-12-09T12:00:00Z"}
ALLOW = Decision("allow")


def _http(status: int = 200, body: dict | list | None = None) -> httpx.Response:
    request = httpx.Request("POST", "https://gateway.local/test")
    if body is None:
        return httpx.Response(status, text="boom", request=request)
    return httpx.Response(status, json=body, request=request)


@pytest.fixture
def gateway(monkeypatch):
    send = AsyncMock(return_value=_http(200, {"id": "ev-1"}))
    monkeypatch.setattr(tools, "_send_gateway_request", send)
    monkeypatch.setattr(tools, "get_client", lambda: AsyncMock())
    tools.clear_tool_cache()
    yield send
    tools.clear_tool_cache()


def _view(row: dict) -> dict:
    return {k: v for k, v in row.items() if k != "id"}


def _block(name: str, args: dict, tid: str = "tu1") -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", id=tid, name=name, input=args)


def _task(title: str, tid: str | None = None) -> SimpleNamespace:
    return _block("create_task", {"list_id": "l-1", "title": title}, tid or f"tu_{title}")


def _reply(stop_reason: str, *blocks) -> SimpleNamespace:
    return SimpleNamespace(stop_reason=stop_reason, content=list(blocks), usage=None)


_END = _reply("end_turn", SimpleNamespace(type="text", text="done"))


async def test_a_write_leaves_one_row_with_its_caller_and_outcome(gateway, recorded_rows):
    """A non-GET tool run through execute_tool leaves exactly one row: actor, tool, args, done."""
    result = await tools.execute_tool("create_event", EVENT, CHAT)
    assert result.status == "success"
    assert [_view(r) for r in recorded_rows] == [
        {
            "actor": "chat",
            "session_id": str(SID),
            "run_id": None,
            "interactive": True,
            "approval": None,
            "ability": "calendar",
            "tool": "create_event",
            "args": EVENT,
            "cls": "reversible",
            "outward": False,
            "tainted": False,
            "decision": "allow",
            "reason": "",
            "status": "done",
            "result_summary": result.content[:300],
        }
    ]


async def test_a_get_tool_leaves_no_row(gateway, recorded_rows):
    """A plain read, get_tasks, is not recorded."""
    gateway.return_value = _http(200, [{"id": "t-1"}])
    result = await tools.execute_tool("get_tasks", {"list_id": "l-1"}, CHAT)
    assert result.status == "success"
    assert recorded_rows == []


async def test_an_unknown_tool_leaves_no_row(gateway, recorded_rows):
    """A name that is not in the tool index gets its unknown-tool error and no row."""
    result = await tools.execute_tool("no_such_tool", {}, CHAT)
    assert result.status == "error"
    assert recorded_rows == []


async def test_an_internal_tool_leaves_a_row(monkeypatch, recorded_rows):
    """An INTERNAL tool that is not a read, memory_update, leaves a row."""
    fact = {"fact_type": "preference", "key": "k", "value": "v"}
    monkeypatch.setattr(tools, "upsert_fact", AsyncMock(return_value=fact))
    result = await tools.execute_tool("memory_update", fact, CHAT)
    assert result.status == "success"
    assert [(r["tool"], r["status"]) for r in recorded_rows] == [("memory_update", "done")]


@pytest.mark.parametrize("name", ["create_event", "memory_update"])
async def test_when_the_row_cannot_be_opened_the_tool_does_not_run(
    monkeypatch, gateway, recorded_rows, name
):
    """A failing open_row stops both the gateway call and the internal handler, with an error."""
    upsert = AsyncMock()

    async def refuse(ctx, tool, args, c, decision):
        raise RuntimeError("db down")

    monkeypatch.setattr(store, "open_row", refuse)
    monkeypatch.setattr(tools, "upsert_fact", upsert)
    args = (
        {"fact_type": "preference", "key": "k", "value": "v"} if name == "memory_update" else EVENT
    )
    result = await tools.execute_tool(name, args, CHAT)
    assert result.status == "error"
    assert "record" in result.content.lower()
    gateway.assert_not_awaited()
    upsert.assert_not_awaited()
    assert recorded_rows == []


async def test_a_failed_gateway_call_leaves_its_row_failed(gateway, recorded_rows):
    """A gateway 500 closes the row as failed, not done."""
    gateway.return_value = _http(500)
    result = await tools.execute_tool("create_event", EVENT, CHAT)
    assert result.status == "error"
    assert [(r["tool"], r["status"]) for r in recorded_rows] == [("create_event", "failed")]
    assert recorded_rows[0]["result_summary"] == result.content[:300]


async def test_a_timed_out_call_leaves_its_row_failed(gateway, recorded_rows):
    """A request that raises still closes its row as failed."""
    gateway.side_effect = httpx.ReadTimeout("slow")
    result = await tools.execute_tool("create_event", EVENT, CHAT)
    assert result.status == "error"
    assert [r["status"] for r in recorded_rows] == ["failed"]


async def test_a_call_a_guard_refuses_leaves_its_row_failed(
    monkeypatch, gateway, recorded_rows, memory_record
):
    """The row opens before the guards, so an allowlist refusal is recorded as failed."""
    monkeypatch.setattr(settings, "email_recipient_allowlist", ["me@example.com"])
    args = {"to": "stranger@example.org", "subject": "hi", "body": "hi"}
    approval = memory_record.seed_held("send_email", args)
    ctx = ToolContext(
        actor="chat", session_id=str(SID), run_id=None, interactive=True, approval=approval
    )
    result = await tools.execute_tool("send_email", args, ctx)
    assert result.status == "error"
    gateway.assert_not_awaited()
    assert [(r["tool"], r["status"]) for r in recorded_rows] == [("send_email", "failed")]


async def test_a_handler_that_raises_leaves_its_row_failed_and_propagates(gateway, recorded_rows):
    """An exception out of the tool closes its row as failed and still reaches the caller."""
    gateway.side_effect = RuntimeError("handler blew up")
    with pytest.raises(RuntimeError, match="handler blew up"):
        await tools.execute_tool("create_event", EVENT, CHAT)
    assert [(r["tool"], r["status"]) for r in recorded_rows] == [("create_event", "failed")]


async def test_cancelling_a_running_tool_leaves_its_row_failed(gateway, recorded_rows):
    """Cancelling the task mid-call closes its row as failed and CancelledError propagates."""
    started = asyncio.Event()

    async def hang(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    gateway.side_effect = hang
    task = asyncio.create_task(tools.execute_tool("create_event", EVENT, CHAT))
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [(r["tool"], r["status"]) for r in recorded_rows] == [("create_event", "failed")]


@pytest.mark.real_record
async def test_args_with_a_nul_character_do_not_stop_the_tool(monkeypatch, gateway):
    """A NUL in an argument, which JSONB refuses, does not stop the tool from running."""
    pool = RecordingPool()
    monkeypatch.setattr(db, "_pool", pool)
    result = await tools.execute_tool("create_event", {"summary": "a\x00b"}, CHAT)
    assert result.status == "success"
    gateway.assert_awaited_once()
    assert pool.calls[0][0].startswith("INSERT INTO change_record")


@pytest.fixture
def think_env(monkeypatch, gateway):
    async def noop(*args, **kwargs):
        return None

    async def no_memory():
        return []

    class Client:
        def __init__(self, responses):
            self.responses = list(responses)
            self.messages = self

        async def create(self, **kwargs):
            return self.responses.pop(0)

    monkeypatch.setattr(think_loop, "get_pool", lambda: FakePool())
    monkeypatch.setattr(think_loop, "load_memory", no_memory)
    monkeypatch.setattr(think_loop, "_save_message", noop)
    monkeypatch.setattr(settings, "llm_cost_tracking", False)

    def install(*responses):
        client = Client(responses)
        monkeypatch.setattr(think_loop, "get_client", lambda: client)

    return install


async def test_a_think_write_leaves_a_think_row_with_a_run_id(think_env, recorded_rows):
    """A run_think write records actor think, the think session, a uuid4 run_id, not interactive."""
    think_env(_reply("tool_use", _task("a")), _END)
    session_id, acted, _ = await think_loop.run_think(None, "morning", None, None)
    assert acted
    [row] = recorded_rows
    assert (row["actor"], row["tool"], row["status"]) == ("think", "create_task", "done")
    assert row["session_id"] == session_id == think_loop._THINK_SESSIONS["morning"]
    assert row["interactive"] is False
    assert uuid.UUID(row["run_id"]).version == 4


async def test_think_records_the_session_id_in_canonical_form(think_env, recorded_rows):
    """A think session id given as a urn:uuid: is recorded as the canonical str(UUID)."""
    think_env(_reply("tool_use", _task("a")), _END)
    await think_loop.run_think(f"urn:uuid:{SID}", None, None, None)
    assert [r["session_id"] for r in recorded_rows] == [str(SID)]


async def test_two_writes_in_one_think_run_share_a_run_id(think_env, recorded_rows):
    """Writes on different turns of one run_think carry the same run_id."""
    think_env(_reply("tool_use", _task("a")), _reply("tool_use", _task("b")), _END)
    await think_loop.run_think(None, "morning", None, None)
    assert [r["args"]["title"] for r in recorded_rows] == ["a", "b"]
    assert len({r["run_id"] for r in recorded_rows}) == 1
    assert recorded_rows[0]["run_id"] is not None


async def test_each_think_run_gets_its_own_run_id(think_env, recorded_rows):
    """Two run_think invocations never share a run_id."""
    think_env(_reply("tool_use", _task("a")), _END, _reply("tool_use", _task("b")), _END)
    await think_loop.run_think(None, "morning", None, None)
    await think_loop.run_think(None, "morning", None, None)
    assert len(recorded_rows) == 2
    assert recorded_rows[0]["run_id"] != recorded_rows[1]["run_id"]


async def test_a_think_stuck_batch_records_every_call_that_ran(think_env, recorded_rows):
    """The batch that trips think's stuck-loop break has a row per call, the one after it too."""
    think_env(
        _reply("tool_use", _task("a", "t1")),
        _reply("tool_use", _task("a", "t2")),
        _reply("tool_use", _task("a", "t3"), _task("b", "t4")),
    )
    await think_loop.run_think(None, "morning", None, None)
    assert Counter(r["args"]["title"] for r in recorded_rows) == {"a": 3, "b": 1}
    assert {r["status"] for r in recorded_rows} == {"done"}
    assert len({r["run_id"] for r in recorded_rows}) == 1


@pytest.fixture(params=["batch", "streaming"])
def run_batch(request, gateway):
    """Run blocks through _execute_regular_tools or its streaming twin; both must record alike."""

    async def run(blocks, counts=None, *, session_type="chat", interactive=True):
        pool, counts = FakePool(), counts if counts is not None else Counter()
        ctx = loop._tool_context(SID, session_type, interactive, None)
        if request.param == "batch":
            return await loop._execute_regular_tools(pool, SID, blocks, counts, 0, ctx)
        return [
            item
            async for item in loop._execute_regular_tools_streaming(
                pool, SID, blocks, counts, 0, ctx
            )
        ]

    return run


@pytest.mark.parametrize("interactive", [True, False])
async def test_a_chat_write_leaves_a_chat_row(run_batch, recorded_rows, interactive):
    """A chat tool batch records actor chat, the session id, no run_id, and its interactive flag."""
    await run_batch([_task("a")], interactive=interactive)
    assert [_view(r) for r in recorded_rows] == [
        {
            "actor": "chat",
            "session_id": str(SID),
            "run_id": None,
            "interactive": interactive,
            "approval": None,
            "ability": "tasks",
            "tool": "create_task",
            "args": {"list_id": "l-1", "title": "a"},
            "cls": "self",
            "outward": False,
            "tainted": False,
            "decision": "allow",
            "reason": "",
            "status": "done",
            "result_summary": recorded_rows[0]["result_summary"],
        }
    ]


async def test_an_automation_write_leaves_an_automation_row(run_batch, recorded_rows):
    """The same batch with session_type automation records actor automation."""
    await run_batch([_task("a")], session_type="automation", interactive=False)
    assert [(r["actor"], r["interactive"]) for r in recorded_rows] == [("automation", False)]


async def test_a_chat_stuck_batch_records_every_call_that_ran(run_batch, recorded_rows):
    """The batch that trips the stuck-loop break has a row per call, those after it too."""
    counts = Counter({tool_sig("create_task", {"list_id": "l-1", "title": "a"}): 2})
    await run_batch([_task("a"), _task("b")], counts)
    assert Counter(r["args"]["title"] for r in recorded_rows) == {"a": 1, "b": 1}
    assert {r["status"] for r in recorded_rows} == {"done"}


@pytest.fixture
def turn_env(monkeypatch, gateway):
    async def noop(*args, **kwargs):
        return None

    async def setup_turn(*args, **kwargs):
        return [{"role": "user", "content": "hi"}], [], []

    class Client(FakeClient):
        async def create(self, **kwargs):
            return self.responses.pop(0)

    monkeypatch.setattr(loop, "get_pool", lambda: FakePool())
    monkeypatch.setattr(loop, "_setup_turn", setup_turn)
    for name in ("_save_message", "_save_assistant", "_save_tool_results", "_finalize_turn"):
        monkeypatch.setattr(loop, name, noop)
    monkeypatch.setattr(settings, "llm_cost_tracking", False)

    def install(*responses):
        client = Client(responses)
        monkeypatch.setattr(loop, "get_client", lambda: client)

    return install


async def test_run_turn_hands_its_session_type_and_interactive_to_the_record(
    turn_env, recorded_rows
):
    """run_turn passes session_type and interactive down to the tool call it makes."""
    turn_env(_reply("tool_use", _task("a")), _END)
    await loop.run_turn(str(SID), "go", interactive=False, session_type="automation")
    assert [(r["actor"], r["interactive"], r["session_id"]) for r in recorded_rows] == [
        ("automation", False, str(SID))
    ]


async def test_run_turn_stream_hands_its_session_type_and_interactive_to_the_record(
    turn_env, recorded_rows
):
    """run_turn_stream passes session_type and interactive down to the tool call it makes."""
    turn_env(_reply("tool_use", _task("a")), _END)
    _ = [
        chunk
        async for chunk in loop.run_turn_stream(
            str(SID), "go", interactive=False, session_type="automation"
        )
    ]
    assert [(r["actor"], r["interactive"], r["session_id"]) for r in recorded_rows] == [
        ("automation", False, str(SID))
    ]


async def test_replaying_a_confirmed_action_records_its_approval(
    gateway, recorded_rows, memory_record
):
    """The pending-action replay leaves a chat row whose approval is the pending action's id."""
    pending_id = uuid.uuid4()
    memory_record.seed_pending(
        "restart_container", {"vmid": 104}, str(SID), approval_id=str(pending_id)
    )

    class PendingPool(FakePool):
        async def fetch(self, sql, *args):
            return [
                {
                    "id": pending_id,
                    "tool_name": "restart_container",
                    "tool_input": json.dumps({"vmid": 104}),
                    "device": "console:desk",
                    "run_id": "run-1",
                    "tainted": False,
                }
            ]

    answer = await loop._handle_pending_actions(PendingPool(), SID, "yes", "console:desk")
    assert answer is not None and answer.startswith("Confirmed.")
    assert [_view(r) for r in recorded_rows] == [
        {
            "actor": "chat",
            "session_id": str(SID),
            "run_id": "run-1",
            "interactive": True,
            "approval": str(pending_id),
            "ability": "homelab",
            "tool": "restart_container",
            "args": {"vmid": 104},
            "cls": "compensable",
            "outward": False,
            "tainted": False,
            "decision": "pause",
            "reason": "restart_container needs confirmation",
            "status": "done",
            "result_summary": recorded_rows[0]["result_summary"],
        }
    ]


class RecordingPool:
    """An asyncpg pool stand-in: every query is kept, answers with id 7, and fails on demand."""

    def __init__(self, fail: bool = False) -> None:
        self.fail, self.calls = fail, []

    async def _query(self, sql, *args):
        self.calls.append((" ".join(sql.split()), args))
        if self.fail:
            raise RuntimeError("db down")
        if any(isinstance(a, str) and ("\x00" in a or "\\u0000" in a) for a in args):
            raise RuntimeError("unsupported Unicode escape sequence \\u0000 cannot be converted")

    async def execute(self, sql, *args):
        await self._query(sql, *args)
        return "OK"

    async def fetchval(self, sql, *args):
        await self._query(sql, *args)
        return 7

    async def fetchrow(self, sql, *args):
        await self._query(sql, *args)
        return {"id": 7}

    async def fetch(self, sql, *args):
        await self._query(sql, *args)
        return [{"id": 7}]

    def acquire(self):
        pool = self

        class Acquired:
            async def __aenter__(self):
                return pool

            async def __aexit__(self, *exc):
                return False

        return Acquired()


@pytest.mark.real_record
async def test_open_row_inserts_a_checked_row_and_returns_its_id(monkeypatch):
    """The real open_row inserts the call's fields into change_record and returns the new id."""
    pool = RecordingPool()
    monkeypatch.setattr(db, "_pool", pool)
    ctx = ToolContext(actor="think", session_id=str(SID), run_id="run-1", interactive=False)
    row_id = await store.open_row(ctx, "create_event", EVENT, None, ALLOW)
    assert row_id == 7
    sql, params = pool.calls[0]
    assert sql.startswith("INSERT INTO change_record")
    assert "checked" in sql or "checked" in params
    assert {"think", "create_event", "run-1"} <= set(params)
    assert EVENT in params or json.dumps(EVENT) in params


@pytest.mark.real_record
async def test_open_row_persists_the_approval(monkeypatch):
    """The real open_row writes ctx.approval into the INSERT."""
    pool = RecordingPool()
    monkeypatch.setattr(db, "_pool", pool)
    ctx = ToolContext(
        actor="chat", session_id=str(SID), run_id=None, interactive=True, approval="42"
    )
    await store.open_row(ctx, "restart_container", {"vmid": 104}, None, ALLOW)
    assert "42" in pool.calls[0][1]


@pytest.mark.real_record
@pytest.mark.parametrize("interactive", [True, False])
async def test_open_row_persists_interactive(monkeypatch, interactive):
    """The real open_row writes ctx.interactive into an interactive column."""
    pool = RecordingPool()
    monkeypatch.setattr(db, "_pool", pool)
    ctx = ToolContext(actor="chat", session_id=str(SID), run_id=None, interactive=interactive)
    await store.open_row(ctx, "create_event", EVENT, None, ALLOW)
    sql, params = pool.calls[0]
    assert "interactive" in sql.split("VALUES")[0]
    assert any(p is interactive for p in params)


@pytest.mark.real_record
async def test_open_row_sends_no_nul_escape_to_postgres(monkeypatch):
    """The JSON param for args holds no \\u0000, which JSONB cannot store."""
    pool = RecordingPool()
    monkeypatch.setattr(db, "_pool", pool)
    await store.open_row(CHAT, "create_event", {"summary": "a\x00b"}, None, ALLOW)
    assert not any(isinstance(p, str) and "\\u0000" in p for p in pool.calls[0][1])


@pytest.mark.real_record
async def test_open_row_raises_when_the_database_fails(monkeypatch):
    """open_row lets a database error out, so execute_tool can refuse to run the tool."""
    monkeypatch.setattr(db, "_pool", RecordingPool(fail=True))
    with pytest.raises(RuntimeError, match="db down"):
        await store.open_row(CHAT, "create_event", EVENT, None, ALLOW)


@pytest.mark.real_record
async def test_close_row_updates_the_row_with_its_outcome(monkeypatch):
    """The real close_row updates the row by id with its status, summary and finish time."""
    pool = RecordingPool()
    monkeypatch.setattr(db, "_pool", pool)
    await store.close_row(7, "done", "all good")
    sql, params = pool.calls[0]
    assert sql.startswith("UPDATE change_record")
    assert {7, "done", "all good"} <= set(params)
    assert "finished_at" in sql


@pytest.mark.real_record
async def test_close_row_swallows_a_database_error_and_logs_it(monkeypatch, caplog):
    """A failing close_row neither raises nor goes unlogged, since the tool already ran."""
    pool = RecordingPool(fail=True)
    monkeypatch.setattr(db, "_pool", pool)
    with caplog.at_level(logging.WARNING):
        assert await store.close_row(7, "failed", "boom") is None
    assert pool.calls and "change_record" in pool.calls[0][0]
    assert any(r.levelno >= logging.WARNING for r in caplog.records)


COLUMNS = [
    "id", "at", "actor", "session_id", "run_id", "interactive", "ability", "tool", "args", "class",
    "outward", "tainted", "decision", "reason", "status", "approval_id", "result_summary",
    "finished_at",
]  # fmt: skip


def _migration() -> str:
    return " ".join(MIGRATION.read_text(encoding="utf-8").split())


def test_the_migration_creates_change_record_idempotently():
    """Migration 050 exists, uses IF NOT EXISTS throughout, and defines every record column."""
    sql = _migration()
    assert "CREATE TABLE IF NOT EXISTS change_record" in sql
    table = sql.split("CREATE TABLE IF NOT EXISTS change_record", 1)[1].split(");", 1)[0]
    for column in COLUMNS:
        assert re.search(rf"(?:\(\s*|,\s*){column} ", table), column
    assert re.search(r"session_id UUID(?: |,)", table)
    assert "interactive BOOLEAN NOT NULL" in table
    assert "REFERENCES" not in sql.upper()
    for create in re.findall(r"CREATE (?:UNIQUE )?INDEX (?:IF NOT EXISTS )?", sql):
        assert "IF NOT EXISTS" in create


def test_the_migration_constrains_status_and_indexes_the_lookups():
    """The status CHECK lists all seven values; run_id, session_id and (tool, at) are indexed."""
    sql = _migration()
    check = re.search(r"CHECK \(status IN \(([^)]*)\)\)", sql)
    assert check, "no CHECK over status"
    values = set(re.findall(r"'(\w+)'", check.group(1)))
    assert values == {"checked", "done", "failed", "held", "released", "denied", "expired"}
    for target in ("(run_id)", "(session_id)", "(tool, at)"):
        assert re.search(
            rf"CREATE INDEX IF NOT EXISTS \w+ ON change_record {re.escape(target)}", sql
        )


@pytest.mark.parametrize("table", ["approvals", "pending_actions"])
def test_the_migration_adds_consumed_at_to_both_approval_tables(table):
    """Migration 050 gives approvals and pending_actions a consumed_at column, idempotently."""
    assert f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS consumed_at TIMESTAMPTZ" in _migration()
