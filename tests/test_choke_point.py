"""Card c0209fa4, slices 3 and 5: the check holds a pause and approve releases it; taint pauses."""

import asyncio
import hashlib
import json
import logging
import re
import typing
import uuid
from collections import Counter
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from app import abilities, db
from app.abilities import classification
from app.agent import loop, think_loop, tools
from app.agent.context import ToolContext
from app.agents import approvals
from app.automations import runner
from app.automations import store as run_store
from app.config import Settings, settings
from app.policy import Decision, decide
from app.record import store
from app.routers import approvals as approvals_router
from tests.conftest import sensitive_names
from tests.test_change_record import _END, RecordingPool, _block, _http, _reply
from tests.test_conversational_cards import FakePool, FakeStream
from tests.test_policy import tool_call

SID = uuid.UUID("dddddddd-dddd-dddd-dddd-dddddddddddd")
OTHER_SID = uuid.UUID("eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee")
APPROVAL = uuid.UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")
DESK = "console:desk"

CHAT = ToolContext("chat", str(SID), None, True)
AUTOMATION = ToolContext("automation", str(SID), None, True)
THINK = ToolContext("think", str(SID), "run-1", False)

EMAIL = {"to": "a@example.com", "subject": "hi", "body": "hi"}
COMMENT = {"owner": "o", "repo": "r", "number": 1, "body": "hi"}
EVENT = {"summary": "Lunch", "start": "2026-12-09T12:00:00Z"}
TASK = {"list_id": "l-1", "title": "a"}
FILE = {"name": "n.md", "content": "x"}
SEARCH = {"query": "q"}

SIX_NEW_ASKS = {
    "create_issue",
    "update_issue",
    "create_pr",
    "add_issue_comment",
    "add_pr_comment",
    "clear_sheet_range",
}


@pytest.fixture
def gateway(monkeypatch):
    send = AsyncMock(return_value=_http(200, {"id": "ev-1"}))
    monkeypatch.setattr(tools, "_send_gateway_request", send)
    monkeypatch.setattr(tools, "get_client", lambda: AsyncMock())
    tools.clear_tool_cache()
    yield send
    tools.clear_tool_cache()


@pytest.fixture
def strict_line(monkeypatch):
    """With the strict flag on, think's create_file is a pause, the held call these tests need."""
    monkeypatch.setattr(settings, "autonomy_line_strict", True)


@pytest.fixture
def holds():
    from app.agent import holds

    return holds


@pytest.fixture
def settle_run(monkeypatch):
    settle = AsyncMock()
    monkeypatch.setattr(run_store, "settle_held_run", settle)
    return settle


class SpyPool:
    """A pool that keeps every statement and finds no pending rows."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple]] = []

    async def execute(self, sql, *args):
        self.calls.append((sql, args))
        return "OK"

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        return []

    def parked(self) -> list[tuple]:
        return [args for sql, args in self.calls if "INSERT INTO pending_actions" in sql]


class ScriptedClient:
    """A model that answers each call, streamed or not, with its next scripted reply."""

    def __init__(self, replies) -> None:
        self.messages = self
        self.replies = list(replies)

    async def create(self, **kwargs):
        return self.replies.pop(0)

    def stream(self, **kwargs):
        return FakeStream(self.replies.pop(0))


class Turn:
    """The chat loop over a spy pool, with a model that calls the given tools once, then ends."""

    def __init__(self, monkeypatch) -> None:
        self.pool = SpyPool()
        self.monkeypatch = monkeypatch

    def install(self, *blocks) -> None:
        client = ScriptedClient([_reply("tool_use", *blocks), _END])
        self.monkeypatch.setattr(loop, "get_client", lambda: client)

    async def run(self, *blocks, streamed=False) -> list[tuple[str, dict]]:
        self.install(*blocks)
        events: list[tuple[str, dict]] = []
        if streamed:
            async for chunk in loop.run_turn_stream(str(SID), "go", device=DESK):
                if not chunk.startswith(":"):
                    name, data = chunk.strip().split("\n", 1)
                    events.append((name.removeprefix("event: "), json.loads(data[len("data: ") :])))
        else:
            await loop.run_turn(str(SID), "go", device=DESK)
        return events


@pytest.fixture
def turn(monkeypatch, gateway):
    env = Turn(monkeypatch)

    async def noop(*args, **kwargs):
        return None

    async def setup_turn(*args, **kwargs):
        return [{"role": "user", "content": "hi"}], [], []

    monkeypatch.setattr(loop, "get_pool", lambda: env.pool)
    monkeypatch.setattr(loop, "_setup_turn", setup_turn)
    for name in ("_save_message", "_save_assistant", "_save_tool_results", "_finalize_turn"):
        monkeypatch.setattr(loop, name, noop)
    monkeypatch.setattr(settings, "llm_cost_tracking", False)
    return env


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


@pytest.fixture(params=["batch", "streaming"])
def batch(request, gateway):
    """Run blocks through _execute_regular_tools or its streaming twin; both must act alike."""
    pool = SpyPool()

    async def run(blocks, *, session_type, interactive):
        actor = "automation" if session_type == "automation" else "chat"
        ctx = ToolContext(actor, str(SID), None, interactive)
        args = (pool, SID, blocks, Counter(), 0, ctx)
        if request.param == "batch":
            results, _ = await loop._execute_regular_tools(*args)
            return [result for _, result in results], pool
        return [result async for _, result, _ in loop._execute_regular_tools_streaming(*args)], pool

    return run


@pytest.fixture
async def router(memory_record, monkeypatch):
    async def decide_over_the_stub(approval_id, verdict):
        approval = memory_record.approvals.get(str(approval_id))
        if approval is None or approval["status"] != "pending":
            return None
        approval["status"] = verdict
        return {
            "id": approval_id,
            "kind": approval["kind"],
            "status": verdict,
            "title": "held",
            "payload": approval["payload"],
        }

    monkeypatch.setattr(approvals, "decide", decide_over_the_stub)
    app = FastAPI()
    app.include_router(approvals_router.router, prefix="/approvals")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


def _held_row(memory_record, approval_id: str) -> dict:
    payload = memory_record.approvals[approval_id]["payload"]
    return {"id": uuid.UUID(approval_id), "payload": payload}


def _the_one_approval(memory_record) -> str:
    [approval_id] = memory_record.approvals
    return approval_id


async def _approve(memory_record, holds, approval_id: str):
    memory_record.approvals[approval_id]["status"] = "approved"
    return await holds.release(_held_row(memory_record, approval_id))


async def test_a_think_create_file_is_held_and_runs_once_on_approve(
    strict_line, think_env, gateway, memory_record, holds
):
    """Think's create_file is held with its payload; an approval runs it once and settles it."""
    think_env(_reply("tool_use", _block("create_file", FILE)), _END)
    session_id, acted, _ = await think_loop.run_think(None, "morning", None, None)
    assert acted is False
    gateway.assert_not_awaited()
    [row] = memory_record.rows
    assert (row["actor"], row["tool"], row["status"], row["decision"]) == (
        "think",
        "create_file",
        "held",
        "pause",
    )
    approval_id = _the_one_approval(memory_record)
    approval = memory_record.approvals[approval_id]
    assert row["approval"] == approval_id
    assert (approval["kind"], approval["status"]) == ("held_action", "pending")
    payload = approval["payload"]
    assert {k: payload[k] for k in ("tool", "args", "args_hash", "actor", "session_id")} == {
        "tool": "create_file",
        "args": FILE,
        "args_hash": store.args_hash(FILE),
        "actor": "think",
        "session_id": session_id,
    }
    assert uuid.UUID(payload["run_id"]).version == 4

    result = await _approve(memory_record, holds, approval_id)
    assert result.status == "success"
    gateway.assert_awaited_once()
    released, ran = memory_record.rows
    assert released["status"] == "released"
    assert (ran["actor"], ran["tool"], ran["approval"], ran["status"]) == (
        "think",
        "create_file",
        approval_id,
        "done",
    )


async def test_a_second_release_of_the_same_row_runs_nothing(
    strict_line, gateway, memory_record, holds
):
    """A second release of the same approved row returns None and dispatches nothing."""
    await tools.execute_tool("create_file", FILE, THINK)
    approval_id = _the_one_approval(memory_record)
    assert await _approve(memory_record, holds, approval_id) is not None
    assert await holds.release(_held_row(memory_record, approval_id)) is None
    gateway.assert_awaited_once()


async def test_a_second_approve_of_the_same_row_runs_nothing(
    strict_line, router, gateway, memory_record
):
    """The router answers a second approve of the same row with a 409 and runs nothing more."""
    await tools.execute_tool("create_file", FILE, THINK)
    approval_id = _the_one_approval(memory_record)
    first = await router.post(f"/approvals/{approval_id}/approve")
    assert first.status_code == 200
    assert first.json()["released"]["status"] == "success"
    second = await router.post(f"/approvals/{approval_id}/approve")
    assert second.status_code == 409
    gateway.assert_awaited_once()


def _assert_parked_once(pool: SpyPool, name: str, args: dict) -> None:
    """One park, for DESK, in a uuid4 run that has read no outside content."""
    [(sid, parked_name, parked_args, device, run_id, tainted)] = pool.parked()
    assert (sid, parked_name, parked_args, device) == (SID, name, json.dumps(args), DESK)
    assert uuid.UUID(run_id).version == 4
    assert tainted is False


async def _asks(turn, gateway, name: str, args: dict, streamed: bool) -> None:
    events = await turn.run(_block(name, args), streamed=streamed)
    _assert_parked_once(turn.pool, name, args)
    gateway.assert_not_awaited()
    if streamed:
        names = [n for n, _ in events]
        done = names.index("tool_done")
        assert events[done][1]["status"] == "awaiting_confirmation"
        assert names[done + 1] == "ui_block"
        assert events[done + 1][1]["component"] == "ConfirmCard"


@pytest.mark.parametrize("streamed", [True, False])
async def test_a_chat_github_comment_asks(turn, gateway, streamed):
    """A chat add_issue_comment parks in pending_actions and is not dispatched."""
    await _asks(turn, gateway, "add_issue_comment", COMMENT, streamed)


@pytest.mark.parametrize("streamed", [True, False])
async def test_chat_delete_event_still_asks(turn, gateway, streamed):
    """A chat delete_event still parks in pending_actions and is not dispatched."""
    await _asks(turn, gateway, "delete_event", {"event_id": "ev-1"}, streamed)


@pytest.mark.parametrize(
    "case", ["no approval", "not a uuid", "in neither table", "still pending", "consumed"]
)
async def test_a_call_with_no_valid_approval_is_refused(gateway, memory_record, case):
    """A paused call without a valid approval is refused, and its row ends failed with pause."""
    approval = {
        "no approval": None,
        "not a uuid": "42",
        "in neither table": str(uuid.uuid4()),
        "still pending": memory_record.seed_held("send_email", EMAIL, status="pending"),
        "consumed": memory_record.seed_held("send_email", EMAIL, consumed=True),
    }[case]
    ctx = ToolContext("chat", str(SID), None, True, approval=approval)
    result = await tools.execute_tool("send_email", EMAIL, ctx)
    assert result.status == "error"
    assert result.content.startswith("Not run")
    gateway.assert_not_awaited()
    assert [(r["status"], r["decision"]) for r in memory_record.rows] == [("failed", "pause")]


@pytest.mark.parametrize("case", ["held args", "pending args", "pending session"])
async def test_a_mismatched_args_hash_is_refused(gateway, memory_record, case):
    """An approval for other args, or a pending action from another session, is not consumed."""
    session = str(SID)
    if case == "held args":
        approval = memory_record.seed_held("send_email", {**EMAIL, "to": "a@x"})
        call = ("send_email", {**EMAIL, "to": "b@x"}, session)
        table = memory_record.approvals
    elif case == "pending args":
        approval = memory_record.seed_pending("restart_container", {"vmid": 104}, session)
        call = ("restart_container", {"vmid": 105}, session)
        table = memory_record.pending
    else:
        approval = memory_record.seed_pending("restart_container", {"vmid": 104}, session)
        call = ("restart_container", {"vmid": 104}, str(OTHER_SID))
        table = memory_record.pending
    name, args, session_id = call
    ctx = ToolContext("chat", session_id, None, True, approval=approval)
    result = await tools.execute_tool(name, args, ctx)
    assert result.status == "error"
    assert result.content.startswith("Not run")
    gateway.assert_not_awaited()
    assert table[approval]["consumed"] is False


async def test_an_automation_with_a_held_action_ends_needs_approval_then_done(
    turn, gateway, memory_record, holds, settle_run
):
    """An automation's add_issue_comment is held, ends needs_approval; approve settles its run."""
    turn.install(_block("add_issue_comment", COMMENT))
    automation = {"outputs": {}, "action": {"prompt": "go"}, "trigger": {}}
    status, text, sid = await runner._run_prompt(automation)
    assert status == "needs_approval"
    assert turn.pool.parked() == []
    gateway.assert_not_awaited()
    approval_id = _the_one_approval(memory_record)
    approval = memory_record.approvals[approval_id]
    assert (approval["status"], approval["payload"]["session_id"]) == ("pending", str(sid))

    await _approve(memory_record, holds, approval_id)
    settle_run.assert_awaited_once_with(str(sid))


async def test_with_the_strict_flag_on_a_chat_create_event_asks(monkeypatch, turn, gateway):
    """With autonomy_line_strict on, a chat create_event parks and is not dispatched."""
    monkeypatch.setattr(settings, "autonomy_line_strict", True)
    await turn.run(_block("create_event", EVENT))
    _assert_parked_once(turn.pool, "create_event", EVENT)
    gateway.assert_not_awaited()


async def test_with_the_strict_flag_off_a_chat_create_event_runs(monkeypatch, turn, gateway):
    """With autonomy_line_strict off, a chat create_event is dispatched and not parked."""
    monkeypatch.setattr(settings, "autonomy_line_strict", False)
    await turn.run(_block("create_event", EVENT))
    assert turn.pool.parked() == []
    gateway.assert_awaited_once()


@pytest.mark.parametrize("actor", ["chat", "automation", "think"])
@pytest.mark.parametrize("interactive", [True, False])
def test_rule_1_pauses_a_sensitive_tool_for_every_actor(monkeypatch, actor, interactive):
    """A sensitive tool pauses for every actor and both interactive values, switch off or not."""
    monkeypatch.setattr(settings, "confirmation_required", False)
    call = tool_call(
        tool="send_email", actor=actor, interactive=interactive, cls="read", in_sensitive_tools=True
    )
    assert decide(call) == Decision("pause", "send_email needs confirmation")


@pytest.mark.parametrize(
    ("tool", "cls", "outward", "reason"),
    [
        ("add_issue_comment", "irreversible", True, "add_issue_comment is irreversible"),
        ("create_issue", "compensable", True, "create_issue is outward"),
        ("clear_sheet_range", "irreversible", False, "clear_sheet_range is irreversible"),
        ("create_widget", None, False, "create_widget has no class"),
    ],
)
def test_rule_2_pauses_irreversible_outward_and_unclassified(tool, cls, outward, reason):
    """An irreversible, outward or unclassified tool pauses with the reason that names why."""
    call = tool_call(tool=tool, cls=cls, outward=outward)
    assert decide(call) == Decision("pause", reason)


@pytest.mark.parametrize("cls", ["reversible", "compensable"])
def test_rule_3_follows_the_strict_flag(monkeypatch, cls):
    """A reversible or compensable inward tool allows with the flag off and pauses with it on."""
    monkeypatch.setattr(settings, "autonomy_line_strict", False)
    assert decide(tool_call(tool="create_event", cls=cls)).verdict == "allow"
    monkeypatch.setattr(settings, "autonomy_line_strict", True)
    assert decide(tool_call(tool="create_event", cls=cls)) == Decision(
        "pause", f"create_event is {cls} and autonomy_line_strict is on"
    )


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("cls", ["read", "self"])
def test_rule_3_leaves_read_and_self_alone(monkeypatch, cls, strict):
    """A read or self tool allows whether the strict flag is on or off."""
    monkeypatch.setattr(settings, "autonomy_line_strict", strict)
    assert decide(tool_call(tool="get_tasks", cls=cls)).verdict == "allow"


def test_the_strict_flag_defaults_off():
    """Settings declares autonomy_line_strict with a default of False."""
    assert Settings.model_fields["autonomy_line_strict"].default is False


def test_args_hash_is_canonical_sha256():
    """args_hash is the sha256 of sorted, compact JSON, so key order is ignored and values count."""
    args = {"b": 1, "a": [1, {"z": "é"}]}
    canonical = json.dumps(args, sort_keys=True, separators=(",", ":"))
    assert store.args_hash(args) == hashlib.sha256(canonical.encode()).hexdigest()
    assert store.args_hash({"a": 1, "b": 2}) == store.args_hash({"b": 2, "a": 1})
    assert store.args_hash({"a": 1}) != store.args_hash({"a": 2})
    assert len(store.args_hash({"a": "\ud800"})) == 64


def test_check_call_builds_the_tool_call(monkeypatch):
    """check_call hands decide a ToolCall with the call's hash, actor, class and sensitivity."""
    seen = []

    def spy(call):
        seen.append(call)
        return Decision("allow")

    monkeypatch.setattr(tools, "decide", spy)
    tools.check_call("add_issue_comment", COMMENT, CHAT)
    tools.check_call("create_file", FILE, THINK)
    tools.check_call("send_email", EMAIL, THINK)
    assert seen[0] == tool_call(
        tool="add_issue_comment",
        args_hash=store.args_hash(COMMENT),
        actor="chat",
        interactive=True,
        cls="irreversible",
        outward=True,
        tainted=False,
        in_sensitive_tools=False,
    )
    asked = seen[1]
    assert (asked.actor, asked.interactive, asked.in_sensitive_tools, asked.in_actor_tools) == (
        "think",
        False,
        False,
        True,
    )
    refused = seen[2]
    assert (refused.in_sensitive_tools, refused.in_actor_tools) == (True, False)
    assert tools.check_call("no_such_tool", {}, CHAT).verdict == "allow"
    assert len(seen) == 3


def test_exactly_six_tools_newly_ask_in_chat(monkeypatch):
    """With strict off, only these six tools beyond the sensitive ones pause in chat."""
    monkeypatch.setattr(settings, "autonomy_line_strict", False)
    pausing = {t.name for t in tools.TOOLS if tools.check_call(t.name, {}, CHAT).verdict == "pause"}
    assert pausing - sensitive_names() == SIX_NEW_ASKS


@pytest.mark.parametrize(
    ("ctx", "confirmation", "expected"),
    [
        (CHAT, True, True),
        (CHAT, False, False),
        (ToolContext("chat", str(SID), None, False), True, False),
        (AUTOMATION, True, False),
        (THINK, True, False),
        (ToolContext("think", str(SID), "run-1", True), True, False),
    ],
)
def test_parks_in_chat(monkeypatch, ctx, confirmation, expected):
    """Only an interactive chat call with confirmation on parks; every other pause is held."""
    monkeypatch.setattr(settings, "confirmation_required", confirmation)
    assert tools.parks_in_chat(ctx) is expected


@pytest.mark.parametrize("tainted", [False, True])
@pytest.mark.parametrize("strict", [False, True])
def test_the_pre_check_agrees_with_execute_tool(monkeypatch, strict, tainted):
    """Chat's pre-check asks exactly when check_call pauses for every tool, never in automation."""
    monkeypatch.setattr(settings, "autonomy_line_strict", strict)
    chat = ToolContext("chat", str(SID), None, True, tainted=tainted)
    automation = ToolContext("automation", str(SID), None, True, tainted=tainted)
    for tool in tools.TOOLS:
        block = _block(tool.name, {})
        expected = tools.check_call(tool.name, {}, chat).verdict == "pause"
        assert loop._asks_in_chat(block, chat) is expected, tool.name
        assert loop._asks_in_chat(block, automation) is False, tool.name


@pytest.mark.parametrize("who", ["chat", "automation", "think", "approved", "read"])
async def test_block_binds_for_every_actor(monkeypatch, gateway, memory_record, who):
    """A block is refused for every actor, with a valid approval, and for a plain read."""
    monkeypatch.setattr(tools, "check_call", lambda name, args, ctx: Decision("block", "x"))
    approved = ToolContext(
        "chat", str(SID), None, True, approval=memory_record.seed_held("create_task", TASK)
    )
    name, args, ctx = {
        "chat": ("create_task", TASK, CHAT),
        "automation": ("create_task", TASK, AUTOMATION),
        "think": ("create_task", TASK, THINK),
        "approved": ("create_task", TASK, approved),
        "read": ("get_tasks", {"list_id": "l-1"}, CHAT),
    }[who]
    result = await tools.execute_tool(name, args, ctx)
    assert (result.status, result.content) == ("error", "Not run: x.")
    gateway.assert_not_awaited()
    assert [(r["decision"], r["status"]) for r in memory_record.rows] == [("block", "failed")]
    assert memory_record.consumes == []


async def test_a_plain_read_touches_no_store(gateway, memory_record):
    """get_tasks with an approval in its ctx makes no store call at all."""
    gateway.return_value = _http(200, [{"id": "t-1"}])
    approval = memory_record.seed_held("get_tasks", {"list_id": "l-1"})
    ctx = ToolContext("chat", str(SID), None, True, approval=approval)
    result = await tools.execute_tool("get_tasks", {"list_id": "l-1"}, ctx)
    assert result.status == "success"
    assert (memory_record.rows, memory_record.consumes, memory_record.holds) == ([], [], [])
    assert memory_record.approvals[approval]["consumed"] is False


async def test_a_self_write_opens_one_row_only(gateway, memory_record):
    """create_task opens exactly one row and makes no consume or hold call."""
    result = await tools.execute_tool("create_task", TASK, CHAT)
    assert result.status == "success"
    assert [r["tool"] for r in memory_record.rows] == ["create_task"]
    assert (memory_record.consumes, memory_record.holds) == ([], [])


async def test_an_allowed_call_leaves_its_approval_unused(gateway, memory_record):
    """A call the rules allow runs and leaves its valid approval unconsumed."""
    approval = memory_record.seed_held("create_task", TASK)
    ctx = ToolContext("chat", str(SID), None, True, approval=approval)
    result = await tools.execute_tool("create_task", TASK, ctx)
    assert result.status == "success"
    assert memory_record.consumes == []
    assert memory_record.approvals[approval]["consumed"] is False


async def test_a_held_result_says_held(strict_line, gateway, memory_record):
    """A held call returns status held, no error, and text naming the tool and its approval."""
    result = await tools.execute_tool("create_file", FILE, THINK)
    approval_id = _the_one_approval(memory_record)
    assert (result.status, result.error, result.duration_ms) == ("held", None, 0)
    assert "Held" in result.content and "create_file" in result.content
    assert approval_id in result.content
    assert "Do not call it again" in result.content


@pytest.mark.parametrize(("strict", "acted"), [(True, False), (False, True)])
async def test_think_counts_a_held_write_as_not_acted(
    monkeypatch, think_env, gateway, memory_record, strict, acted
):
    """Think's create_file is held with strict on and so does not count as acted."""
    monkeypatch.setattr(settings, "autonomy_line_strict", strict)
    think_env(_reply("tool_use", _block("create_file", FILE)), _END)
    _, did_act, _ = await think_loop.run_think(None, "morning", None, None)
    assert did_act is acted
    assert gateway.await_count == (0 if strict else 1)


async def test_a_failed_hold_runs_nothing(strict_line, monkeypatch, gateway, memory_record):
    """When the hold cannot be written the call is not run and no row is left."""
    hold = AsyncMock(side_effect=RuntimeError("db down"))
    monkeypatch.setattr(store, "hold", hold)
    result = await tools.execute_tool("create_file", FILE, THINK)
    hold.assert_awaited_once()
    assert result.status == "error"
    assert "record" in result.content.lower()
    gateway.assert_not_awaited()
    assert memory_record.rows == []


async def test_a_think_hold_pushes_once_without_the_call(
    strict_line, gateway, memory_record, held_pushes
):
    """A new think hold sends one permission push that names the tool and leaks nothing else."""
    private = {"name": "secret-name.md", "content": "private body"}
    await tools.execute_tool("create_file", private, THINK)
    await asyncio.sleep(0)
    held_pushes.assert_awaited_once()
    kind, title, body = held_pushes.await_args.args
    assert (kind, title) == ("permission", "Held: create_file")
    assert body == "think is waiting for your approval in the console."
    sent = json.dumps(held_pushes.await_args.args) + json.dumps(held_pushes.await_args.kwargs)
    approval = memory_record.approvals[_the_one_approval(memory_record)]["payload"]
    for secret in (*private.values(), approval["args_hash"], _the_one_approval(memory_record)):
        assert secret not in sent


async def test_a_second_hold_of_the_same_call_pushes_nothing(
    strict_line, gateway, memory_record, held_pushes
):
    """The pending twin of a held call returns its approval and sends no second push."""
    first = await tools.execute_tool("create_file", FILE, THINK)
    second = await tools.execute_tool("create_file", FILE, THINK)
    await asyncio.sleep(0)
    assert first.content == second.content
    assert memory_record.holds == [_the_one_approval(memory_record)]
    held_pushes.assert_awaited_once()


@pytest.mark.parametrize("failure", [RuntimeError("gateway down"), None])
async def test_a_failed_push_leaves_the_call_held(
    strict_line, gateway, memory_record, held_pushes, failure
):
    """A push that raises or is refused neither fails nor undoes the hold."""
    if failure:
        held_pushes.side_effect = failure
    else:
        held_pushes.return_value = False
    result = await tools.execute_tool("create_file", FILE, THINK)
    await asyncio.sleep(0)
    held_pushes.assert_awaited_once()
    assert (result.status, result.ran) == ("held", False)
    assert [r["status"] for r in memory_record.rows] == ["held"]
    assert memory_record.approvals[_the_one_approval(memory_record)]["status"] == "pending"
    gateway.assert_not_awaited()


async def test_a_push_that_never_returns_does_not_delay_the_held_result(
    strict_line, gateway, memory_record, held_pushes
):
    """The push runs in the background, so a hung gateway cannot hold up the tool call."""

    async def hang(*args):
        await asyncio.Event().wait()

    held_pushes.side_effect = hang
    result = await asyncio.wait_for(tools.execute_tool("create_file", FILE, THINK), timeout=1)
    assert result.status == "held"
    await asyncio.sleep(0)
    held_pushes.assert_awaited_once()
    [hung] = [task for task in tools._push_tasks if not task.done()]
    hung.cancel()
    await asyncio.gather(hung, return_exceptions=True)
    await asyncio.sleep(0)
    assert hung not in tools._push_tasks


async def test_a_non_interactive_chat_hold_pushes(gateway, memory_record, held_pushes):
    """Chat with nobody at the console holds like think does and says so on the phone."""
    await tools.execute_tool("send_email", EMAIL, ToolContext("chat", str(SID), None, False))
    await asyncio.sleep(0)
    held_pushes.assert_awaited_once()
    assert held_pushes.await_args.args[2].startswith("chat is waiting")


async def test_an_automation_hold_pushes_nothing_from_the_tool(gateway, memory_record, held_pushes):
    """The runner alerts once per run, so a held automation call sends no push of its own."""
    await tools.execute_tool("send_email", EMAIL, AUTOMATION)
    await asyncio.sleep(0)
    assert [r["status"] for r in memory_record.rows] == ["held"]
    held_pushes.assert_not_awaited()


async def test_a_run_held_on_actions_alerts_once_naming_them(
    gateway, memory_record, held_pushes, settle_run, monkeypatch
):
    """The run's one alert lists the tools held in its session, in the order they were held."""
    alerts = AsyncMock(return_value=True)
    monkeypatch.setattr(runner, "notify_simple", alerts)
    monkeypatch.setattr(settings, "automation_alerts", True)
    monkeypatch.setattr(run_store, "finish_run", AsyncMock())

    async def prompt(automation):
        await tools.execute_tool("send_email", EMAIL, AUTOMATION)
        await tools.execute_tool("add_issue_comment", COMMENT, AUTOMATION)
        await tools.execute_tool("send_email", EMAIL, AUTOMATION)
        return "needs_approval", "held", SID

    monkeypatch.setattr(runner, "_run_prompt", prompt)
    action = {"type": "sazed_prompt"}
    automation = {"id": uuid.uuid4(), "name": "Brief", "outputs": {}, "action": action}
    await runner._execute(automation, uuid.uuid4())
    await asyncio.sleep(0)
    alerts.assert_awaited_once()
    kind, title, body = alerts.await_args.args[:3]
    assert (kind, title) == ("permission", "Needs approval: Brief")
    assert body == "Held for your approval: send_email, add_issue_comment"
    held_pushes.assert_not_awaited()


async def test_a_held_automation_batch_writes_no_action_log(batch, memory_record):
    """A held call is not an error: its action_logs row would show in Activity as one."""
    results, pool = await batch(
        [_block("send_email", EMAIL)], session_type="automation", interactive=True
    )
    assert [r.status for r in results] == ["held"]
    assert [sql for sql, _ in pool.calls if "INSERT INTO action_logs" in sql] == []


async def test_a_held_think_call_writes_no_action_log(
    monkeypatch, think_env, gateway, memory_record
):
    """Think logs the calls that ran, not the one it held."""
    monkeypatch.setattr(settings, "autonomy_line_strict", True)
    think_env(_reply("tool_use", _block("create_file", FILE)), _END)
    pool = SpyPool()
    monkeypatch.setattr(think_loop, "get_pool", lambda: pool)
    await think_loop.run_think(None, "morning", None, None)
    assert [r["status"] for r in memory_record.rows] == ["held"]
    assert [sql for sql, _ in pool.calls if "INSERT INTO action_logs" in sql] == []


async def test_a_ran_call_still_writes_its_action_log(batch, gateway, memory_record):
    """The held-call skip leaves a call that ran logged."""
    results, pool = await batch([_block("get_events", {})], session_type="chat", interactive=True)
    assert [r.status for r in results] == ["success"]
    assert len([sql for sql, _ in pool.calls if "INSERT INTO action_logs" in sql]) == 1


class ListPool:
    """A pool whose approvals SELECT answers with the given rows, as asyncpg would."""

    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows

    async def fetch(self, sql, *args):
        return self.rows if sql.lstrip().startswith("SELECT id, kind") else []


async def test_the_pending_list_carries_a_held_actions_tool_actor_reason_and_args(
    router, monkeypatch
):
    """GET /approvals gives a held_action row what the console's detail panel shows."""
    decision = Decision("pause", "send_email needs confirmation")
    held = {
        "id": APPROVAL,
        "kind": "held_action",
        "title": "think wants to run send_email",
        "requested_by": f"think:{SID}",
        "status": "pending",
        "created_at": "2026-12-09T09:00:00Z",
        "expires_at": "2026-12-10T09:00:00Z",
        "decided_at": None,
        "payload": json.dumps(store.held_payload(THINK, "send_email", EMAIL, decision)),
    }
    step = {**held, "id": OTHER_SID, "kind": "agent_step", "payload": None}
    monkeypatch.setattr(db, "_pool", ListPool([held, step]))
    body = (await router.get("/approvals?status=pending")).json()["approvals"]
    first, second = body
    assert first["id"] == str(APPROVAL)
    assert (first["tool"], first["actor"], first["args"]) == ("send_email", "think", EMAIL)
    assert first["reason"] == "send_email needs confirmation"
    assert (first["created_at"], first["expires_at"]) == (held["created_at"], held["expires_at"])
    assert "payload" not in first
    assert not {"tool", "actor", "reason", "args", "payload"} & second.keys()


async def test_an_older_held_payload_missing_keys_does_not_fail_the_list(router, monkeypatch):
    """A held_action whose payload lacks keys lists with those fields empty, not as a 500."""
    old = {
        "id": APPROVAL,
        "kind": "held_action",
        "title": "think wants to run send_email",
        "requested_by": f"think:{SID}",
        "status": "pending",
        "created_at": "2026-12-09T09:00:00Z",
        "expires_at": "2026-12-10T09:00:00Z",
        "decided_at": None,
        "payload": json.dumps({"tool": "send_email", "actor": "think"}),
    }
    monkeypatch.setattr(db, "_pool", ListPool([old]))
    response = await router.get("/approvals?status=pending")
    assert response.status_code == 200
    [listed] = response.json()["approvals"]
    assert (listed["tool"], listed["actor"]) == ("send_email", "think")
    assert (listed["reason"], listed["args"]) == (None, None)


async def test_an_automation_batch_holds_and_never_parks(batch, memory_record):
    """An automation batch with interactive on holds send_email and writes no pending_actions."""
    results, pool = await batch(
        [_block("send_email", EMAIL)], session_type="automation", interactive=True
    )
    assert [r.status for r in results] == ["held"]
    assert [(r["actor"], r["status"]) for r in memory_record.rows] == [("automation", "held")]
    assert pool.parked() == []


async def test_deny_records_denied_and_settles_the_run_for_an_automation(
    router, gateway, memory_record, settle_run
):
    """Denying an automation's held action records denied, settles its run and runs nothing."""
    await tools.execute_tool("send_email", EMAIL, AUTOMATION)
    approval_id = _the_one_approval(memory_record)
    response = await router.post(f"/approvals/{approval_id}/deny")
    assert response.status_code == 200
    assert [r["status"] for r in memory_record.rows] == ["denied"]
    settle_run.assert_awaited_once_with(str(SID))
    gateway.assert_not_awaited()


async def test_deny_records_denied_without_settling_a_run_for_think(
    strict_line, router, gateway, memory_record, settle_run
):
    """Denying think's held action records denied and settles no automation run."""
    await tools.execute_tool("create_file", FILE, THINK)
    approval_id = _the_one_approval(memory_record)
    response = await router.post(f"/approvals/{approval_id}/deny")
    assert response.status_code == 200
    assert [r["status"] for r in memory_record.rows] == ["denied"]
    settle_run.assert_not_awaited()
    gateway.assert_not_awaited()


class ExpiryPool:
    """A pool whose UPDATE ... RETURNING answers with the rows that just expired."""

    def __init__(self, rows) -> None:
        self.rows = rows

    async def fetch(self, sql, *args):
        return self.rows

    async def execute(self, sql, *args):
        return "UPDATE 2"


async def test_expiry_records_expired(monkeypatch, gateway, memory_record, settle_run):
    """expire_old settles an expired held_action as expired and leaves an agent_step alone."""
    await tools.execute_tool("send_email", EMAIL, AUTOMATION)
    approval_id = _the_one_approval(memory_record)
    held = {
        "id": uuid.UUID(approval_id),
        "kind": "held_action",
        "payload": json.dumps(memory_record.approvals[approval_id]["payload"]),
    }
    step = {
        "id": uuid.uuid4(),
        "kind": "agent_step",
        "payload": json.dumps({"run_id": str(uuid.uuid4())}),
    }
    monkeypatch.setattr(approvals, "get_pool", lambda: ExpiryPool([held, step]))
    await approvals.expire_old()
    assert memory_record.settled == [(approval_id, "expired")]
    assert [r["status"] for r in memory_record.rows] == ["expired"]
    settle_run.assert_awaited_once_with(str(SID))


class ReplayPool:
    """A pool that keeps offering one pending restart, as a redelivered 'yes' would see it."""

    def __init__(self, pending_id: uuid.UUID) -> None:
        self.pending_id = pending_id

    async def fetch(self, sql, *args):
        return [
            {
                "id": self.pending_id,
                "tool_name": "restart_container",
                "tool_input": json.dumps({"vmid": 104}),
                "device": DESK,
                "run_id": "run-1",
                "tainted": False,
            }
        ]

    async def execute(self, sql, *args):
        return "OK"


async def test_the_confirmed_replay_consumes_its_pending_action(gateway, memory_record):
    """A confirmed pending action runs once; a second replay of the same row is refused."""
    pending_id = uuid.uuid4()
    memory_record.seed_pending(
        "restart_container", {"vmid": 104}, str(SID), approval_id=str(pending_id)
    )
    pool = ReplayPool(pending_id)
    first = await loop._handle_pending_actions(pool, SID, "yes", DESK)
    assert first.startswith("Confirmed.") and "Not run" not in first
    gateway.assert_awaited_once()
    second = await loop._handle_pending_actions(pool, SID, "yes", DESK)
    assert second.startswith("Confirmed. Not run:")
    gateway.assert_awaited_once()


async def test_chat_with_confirmation_off_holds_instead_of_parking(
    monkeypatch, turn, gateway, memory_record
):
    """With confirmation_required off, a chat send_email is held, not parked or run."""
    monkeypatch.setattr(settings, "confirmation_required", False)
    await turn.run(_block("send_email", EMAIL))
    assert turn.pool.parked() == []
    assert [r["status"] for r in memory_record.rows] == ["held"]
    gateway.assert_not_awaited()


class StorePool(RecordingPool):
    """A RecordingPool that logs transactions, gives an approvals INSERT its id, answers scalars."""

    def __init__(self, fail: bool = False, scalar: int = 7, empty: bool = False) -> None:
        super().__init__(fail)
        self.scalar, self.empty = scalar, empty

    def _answer(self, sql, scalar, row):
        if "INSERT INTO approvals" in " ".join(sql.split()):
            return row(APPROVAL)
        return None if self.empty else scalar

    async def fetchval(self, sql, *args):
        await self._query(sql, *args)
        return self._answer(sql, self.scalar, lambda approval: approval)

    async def fetchrow(self, sql, *args):
        await self._query(sql, *args)
        return self._answer(sql, {"id": 7}, lambda approval: {"id": approval})

    async def fetch(self, sql, *args):
        await self._query(sql, *args)
        return self._answer(sql, [{"id": 7}], lambda approval: [{"id": approval}]) or []

    def transaction(self):
        pool = self

        class Transaction:
            async def __aenter__(self):
                pool.calls.append(("BEGIN", ()))

            async def __aexit__(self, kind, *rest):
                pool.calls.append(("ROLLBACK" if kind else "COMMIT", ()))
                return False

        return Transaction()


def _written(sql: str, params: tuple, value: str) -> bool:
    return f"'{value}'" in sql or value in params


@pytest.mark.real_record
async def test_settle_held_run_sql(monkeypatch):
    """settle_held_run moves a needs_approval run by session text once no held action waits."""
    pool = StorePool()
    monkeypatch.setattr(db, "_pool", pool)
    await run_store.settle_held_run(str(SID))
    [(sql, params)] = pool.calls
    low = sql.lower()
    assert low.startswith("update automation_runs")
    assert "session_id::text = $1" in low and "$1::uuid" not in low
    assert "status = 'needs_approval'" in low
    assert "not exists" in low
    assert "kind = 'held_action'" in low and "status = 'pending'" in low
    assert "status = 'approved'" in low
    assert "'success'" in low and "'skipped'" in low
    assert params == (str(SID),)


def test_held_payload_carries_what_release_needs():
    """held_payload holds the tool, args, hash, caller, run, reason and taint."""
    decision = Decision("pause", "send_email needs confirmation")
    assert store.held_payload(THINK, "send_email", EMAIL, decision) == {
        "tool": "send_email",
        "args": EMAIL,
        "args_hash": store.args_hash(EMAIL),
        "actor": "think",
        "session_id": str(SID),
        "run_id": "run-1",
        "interactive": False,
        "reason": "send_email needs confirmation",
        "tainted": False,
    }


@pytest.mark.real_record
@pytest.mark.parametrize(("scalar", "expected"), [(1, True), (0, False)])
async def test_consume_approval_is_one_statement_over_both_tables(monkeypatch, scalar, expected):
    """consume_approval is one statement that marks a held_action or a pending action consumed."""
    pool = StorePool(scalar=scalar)
    monkeypatch.setattr(db, "_pool", pool)
    got = await store.consume_approval(str(APPROVAL), "send_email", EMAIL, str(SID), "think")
    assert got is expected
    [(sql, params)] = pool.calls
    low = sql.lower()
    assert "update approvals" in low and "update pending_actions" in low
    assert low.count("consumed_at = now()") == 2 and low.count("consumed_at is null") == 2
    for fragment in (
        "kind = 'held_action'",
        "status = 'approved'",
        "payload->>'tool' = $2",
        "payload->'args' = $3::jsonb",
        "payload->>'session_id' is not distinct from $4::uuid::text",
        "payload->>'actor' is not distinct from $5::text",
        "status = 'confirmed'",
        "tool_name = $2",
        "tool_input = $3::jsonb",
        "session_id = $4::uuid",
    ):
        assert fragment in low, fragment
    assert params[:2] == (APPROVAL, "send_email")
    assert json.loads(params[2]) == EMAIL
    assert params[3:] == (str(SID), "think")


@pytest.mark.real_record
async def test_consume_approval_sends_no_query_for_a_non_uuid(monkeypatch):
    """An approval id that is not a uuid is refused without touching the database."""
    pool = StorePool()
    monkeypatch.setattr(db, "_pool", pool)
    assert await store.consume_approval("42", "send_email", EMAIL, str(SID)) is False
    assert pool.calls == []


@pytest.mark.real_record
async def test_hold_inserts_the_approval_then_the_held_row_in_one_transaction(monkeypatch):
    """hold writes a held_action approval and a held pause row, linked by id, in one transaction."""
    pool = StorePool()
    monkeypatch.setattr(db, "_pool", pool)
    decision = Decision("pause", "send_email needs confirmation")
    held = await store.hold(THINK, "send_email", EMAIL, classification("send_email"), decision)
    assert held == store.HeldCall(str(APPROVAL), is_new=True)
    [(begin, _), (lock, lock_params), (sql1, params1), (sql2, params2), (end, _)] = pool.calls
    assert (begin, end) == ("BEGIN", "COMMIT")
    assert lock.startswith("SELECT pg_advisory_xact_lock(hashtextextended(")
    assert "coalesce($1::text, '')" in lock
    assert lock_params == (str(SID), "send_email", store.args_hash(EMAIL))
    assert sql1.startswith("INSERT INTO approvals")
    assert _written(sql1, params1, "held_action")
    title = "think wants to run send_email"
    assert title in params1 and f"think:{SID}" in params1
    assert EMAIL["to"] not in title
    payload = next(p for p in params1 if isinstance(p, str) and p.startswith("{"))
    assert json.loads(payload) == store.held_payload(THINK, "send_email", EMAIL, decision)
    assert sql2.startswith("INSERT INTO change_record")
    assert _written(sql2, params2, "held") and _written(sql2, params2, "pause")
    assert str(APPROVAL) in params2


@pytest.mark.real_record
async def test_hold_raises_when_the_database_fails(monkeypatch):
    """hold lets a database error out, so execute_tool can refuse to run the tool."""
    monkeypatch.setattr(db, "_pool", StorePool(fail=True))
    with pytest.raises(RuntimeError, match="db down"):
        await store.hold(THINK, "send_email", EMAIL, None, Decision("pause", "r"))


@pytest.mark.real_record
async def test_open_row_writes_the_decision_and_reason(monkeypatch):
    """The real open_row puts the decision's verdict and reason into the INSERT."""
    pool = StorePool()
    monkeypatch.setattr(db, "_pool", pool)
    decision = Decision("pause", "send_email needs confirmation")
    await store.open_row(CHAT, "send_email", EMAIL, classification("send_email"), decision)
    [(sql, params)] = pool.calls
    columns = sql.split("VALUES")[0]
    assert "decision" in columns and "reason" in columns
    assert {"pause", "send_email needs confirmation"} <= set(params)


@pytest.mark.real_record
@pytest.mark.parametrize("empty", [False, True])
async def test_settle_held_moves_only_a_held_row(monkeypatch, empty):
    """settle_held updates the row for an approval id that is still held and says if one moved."""
    pool = StorePool(empty=empty)
    monkeypatch.setattr(db, "_pool", pool)
    moved = await store.settle_held(str(APPROVAL), "released")
    assert moved is (not empty)
    [(sql, params)] = pool.calls
    assert sql.startswith("UPDATE change_record")
    assert "approval_id = $1 AND status = 'held'" in sql
    assert "RETURNING id" in sql
    assert params == (str(APPROVAL), "released")


@pytest.mark.real_record
async def test_held_count_counts_a_sessions_pending_held_actions(monkeypatch):
    """held_count counts pending held_action approvals whose payload names the session."""
    pool = StorePool(scalar=3)
    monkeypatch.setattr(db, "_pool", pool)
    assert await store.held_count(str(SID)) == 3
    [(sql, params)] = pool.calls
    assert "FROM approvals" in sql
    assert "kind = 'held_action'" in sql and "status = 'pending'" in sql
    assert "payload->>'session_id' = $1" in sql
    assert params == (str(SID),)


@pytest.mark.parametrize("failing", ["settle_held", "settle_held_run"])
async def test_one_failed_settle_does_not_stop_the_other_expired_rows(
    monkeypatch, gateway, memory_record, failing
):
    """A settle that fails on one expired held row neither escapes nor skips the next row."""
    await tools.execute_tool("send_email", EMAIL, AUTOMATION)
    await tools.execute_tool(
        "send_email", EMAIL, ToolContext("automation", str(OTHER_SID), None, True)
    )
    first, second = memory_record.approvals
    reached = []

    async def settle_held(approval_id, status):
        if failing == "settle_held" and approval_id == first:
            raise RuntimeError("db down")
        return await memory_record.settle_held(approval_id, status)

    async def settle_run(session_id):
        reached.append(session_id)
        if failing == "settle_held_run" and session_id == str(SID):
            raise RuntimeError("db down")

    monkeypatch.setattr(store, "settle_held", settle_held)
    monkeypatch.setattr(run_store, "settle_held_run", settle_run)
    expired = [
        {
            "id": uuid.UUID(approval_id),
            "kind": "held_action",
            "payload": json.dumps(memory_record.approvals[approval_id]["payload"]),
        }
        for approval_id in (first, second)
    ]
    monkeypatch.setattr(approvals, "get_pool", lambda: ExpiryPool(expired))

    await approvals.expire_old()

    assert (second, "expired") in memory_record.settled
    assert str(OTHER_SID) in reached


async def test_think_does_not_count_a_failed_hold_as_acted(
    monkeypatch, think_env, gateway, memory_record
):
    """A held write whose hold cannot be written ran nothing, so think did not act."""
    monkeypatch.setattr(settings, "autonomy_line_strict", True)
    monkeypatch.setattr(store, "hold", AsyncMock(side_effect=RuntimeError("db down")))
    think_env(_reply("tool_use", _block("create_file", FILE)), _END)
    _, acted, _ = await think_loop.run_think(None, "morning", None, None)
    assert acted is False
    gateway.assert_not_awaited()


INBOX = {"message_id": "m-1"}
PAGE = {"url": "https://example.com/page"}
FACT = {"fact_type": "preference", "key": "k", "value": "v"}
NEW_AUTOMATION = {"name": "Brief", "prompt": "summarise", "cron": "0 8 * * *"}
NOTE = {
    "title": "t",
    "message": "m",
    "url": "https://example.com",
    "url_title": "link",
    "document": "doc",
    "priority": 0,
}
NOTE_FIELDS = {"title", "message", "priority"}
DEPLOY_ALERT = {
    "kind": "deploy_failed",
    "refs": {"url": "https://x"},
    "attachment_base64": "QUJDREVG",
    "attachment_type": "text/plain",
    "priority": 2,
}


def _tainted(actor: str) -> ToolContext:
    return ToolContext(actor, str(SID), "run-1", actor != "think", tainted=True)


@pytest.fixture
def offline(monkeypatch):
    """No DNS lookup for a fetched url and no database write for a remembered fact."""
    monkeypatch.setattr(tools, "_check_ssrf", AsyncMock(return_value=None))
    monkeypatch.setattr(tools, "upsert_fact", AsyncMock(return_value=FACT))


def _later_batch() -> list:
    return [
        _block("fetch_url", PAGE, "t2"),
        _block("memory_update", FACT, "t3"),
        _block("create_automation", NEW_AUTOMATION, "t4"),
    ]


async def _chat_batches(monkeypatch, *batches, streamed=False, **turn_args) -> None:
    client = ScriptedClient([_reply("tool_use", *batch) for batch in batches] + [_END])
    monkeypatch.setattr(loop, "get_client", lambda: client)
    if streamed:
        async for _ in loop.run_turn_stream(str(SID), "go", device=DESK, **turn_args):
            pass
    else:
        await loop.run_turn(str(SID), "go", device=DESK, **turn_args)


def _parked_calls(pool: SpyPool) -> list[str]:
    return [name for _, name, *_ in pool.parked()]


def test_a_tool_context_is_untainted_by_default():
    """ToolContext.tainted defaults to False."""
    assert ToolContext("chat", None, None, True).tainted is False


@pytest.mark.parametrize("streamed", [True, False])
async def test_chat_asks_for_a_later_batch_after_an_outside_read(
    monkeypatch, turn, gateway, offline, memory_record, streamed
):
    """After get_email, a later batch's fetch_url, memory_update and create_automation park."""
    await _chat_batches(
        monkeypatch, [_block("get_email", INBOX, "t1")], _later_batch(), streamed=streamed
    )
    assert _parked_calls(turn.pool) == ["fetch_url", "memory_update", "create_automation"]
    assert gateway.await_count == 1
    assert [r["tool"] for r in memory_record.rows] == ["get_email"]


@pytest.mark.parametrize("streamed", [True, False])
async def test_chat_does_not_ask_in_the_batch_that_reads(
    monkeypatch, turn, gateway, offline, memory_record, streamed
):
    """fetch_url and memory_update in the same batch as get_email run, on one taint snapshot."""
    batch = [
        _block("get_email", INBOX, "t1"),
        _block("fetch_url", PAGE, "t2"),
        _block("memory_update", FACT, "t3"),
    ]
    await _chat_batches(monkeypatch, batch, streamed=streamed)
    assert turn.pool.parked() == []
    assert gateway.await_count == 2
    assert [r["tool"] for r in memory_record.rows] == ["get_email", "fetch_url", "memory_update"]
    assert [r["tainted"] for r in memory_record.rows] == [False, False, False]
    assert len(memory_record.taint_queries) == 1


@pytest.mark.parametrize("streamed", [True, False])
async def test_a_chat_taint_lasts_the_reading_turn_and_the_next_two(
    monkeypatch, turn, gateway, offline, memory_record, streamed
):
    """After get_email, fetch_url asks on turns 2 and 3 and runs on turn 4; each turn records."""
    await _chat_batches(monkeypatch, [_block("get_email", INBOX, "t1")], streamed=streamed)
    assert turn.pool.parked() == []
    asked = []
    for _ in range(3):
        batch = [_block("create_task", TASK, "t2"), _block("fetch_url", PAGE, "t3")]
        await _chat_batches(monkeypatch, batch, streamed=streamed)
        asked.append(len(turn.pool.parked()))
    assert asked == [1, 2, 2]
    assert _parked_calls(turn.pool) == ["fetch_url", "fetch_url"]
    [fetched] = [r for r in memory_record.rows if r["tool"] == "fetch_url"]
    assert (fetched["status"], fetched["tainted"]) == ("done", False)
    assert len({r["run_id"] for r in memory_record.rows}) == 4


@pytest.mark.parametrize("streamed", [True, False])
async def test_a_turn_that_records_nothing_does_not_age_the_taint(
    monkeypatch, turn, gateway, offline, memory_record, streamed
):
    """Turns that leave no row do not count: the taint still holds after three of them."""
    await _chat_batches(monkeypatch, [_block("get_email", INBOX, "t1")], streamed=streamed)
    for _ in range(3):
        await _chat_batches(monkeypatch, [_block("get_tasks", {"list_id": "l"})], streamed=streamed)
    await _chat_batches(monkeypatch, [_block("fetch_url", PAGE, "t3")], streamed=streamed)
    assert _parked_calls(turn.pool) == ["fetch_url"]


@pytest.mark.parametrize("streamed", [True, False])
async def test_a_chat_turn_is_one_run_checked_once_per_batch(
    monkeypatch, turn, gateway, offline, memory_record, streamed
):
    """Both batches of a turn share one uuid4 run_id, and each batch asks the record once."""
    await _chat_batches(
        monkeypatch,
        [_block("get_email", INBOX, "t1")],
        [_block("create_event", EVENT, "t2")],
        streamed=streamed,
    )
    get_email, create_event = memory_record.rows
    assert get_email["run_id"] == create_event["run_id"]
    assert uuid.UUID(get_email["run_id"]).version == 4
    assert memory_record.taint_queries == [get_email["run_id"]] * 2
    assert (create_event["decision"], create_event["tainted"]) == ("allow", True)


async def test_a_tainted_automation_holds_a_later_write(monkeypatch, turn, gateway, memory_record):
    """In an automation turn, a create_event after get_email is held and never parked."""
    client = ScriptedClient(
        [
            _reply("tool_use", _block("get_email", INBOX, "t1")),
            _reply("tool_use", _block("create_event", EVENT, "t2")),
            _END,
        ]
    )
    monkeypatch.setattr(loop, "get_client", lambda: client)
    await loop.run_turn(None, "go", interactive=True, session_type="automation", by_sazed=True)
    assert turn.pool.parked() == []
    assert [(r["actor"], r["tool"], r["status"]) for r in memory_record.rows] == [
        ("automation", "get_email", "done"),
        ("automation", "create_event", "held"),
    ]
    assert gateway.await_count == 1


async def test_a_batch_context_names_the_run_and_reads_its_taint(gateway, memory_record):
    """_batch_context carries actor, session, run and interactive, and the session's taint."""
    assert await loop._batch_context(SID, "chat", True, "run-9") == ToolContext(
        "chat", str(SID), "run-9", True
    )
    assert await loop._batch_context(SID, "automation", False, "run-9") == ToolContext(
        "automation", str(SID), "run-9", False
    )
    await tools.execute_tool("get_email", INBOX, ToolContext("chat", str(SID), "run-9", True))
    assert (await loop._batch_context(SID, "chat", True, "run-9")).tainted is True
    assert (await loop._batch_context(SID, "chat", True, "run-8")).tainted is True
    assert (await loop._batch_context(OTHER_SID, "chat", True, "run-8")).tainted is False


@pytest.mark.parametrize("streamed", [True, False])
async def test_a_batch_runs_on_the_ctx_it_is_given(gateway, memory_record, streamed):
    """The batch runners use the ctx they get: a tainted one holds an automation's create_event."""
    ctx = ToolContext("automation", str(SID), "run-1", True, tainted=True)
    args = (SpyPool(), SID, [_block("create_event", EVENT)], Counter(), 0, ctx)
    if streamed:
        results = [r async for _, r, _ in loop._execute_regular_tools_streaming(*args)]
    else:
        results = [r for _, r in (await loop._execute_regular_tools(*args))[0]]
    assert [r.status for r in results] == ["held"]
    assert [r["tainted"] for r in memory_record.rows] == [True]
    gateway.assert_not_awaited()


async def test_think_holds_a_later_batch_after_an_outside_read(
    think_env, gateway, offline, memory_record
):
    """After get_email, a later batch's web_search, memory_update and create_file are held."""
    think_env(
        _reply("tool_use", _block("get_email", INBOX, "t1")),
        _reply(
            "tool_use",
            _block("web_search", SEARCH, "t2"),
            _block("memory_update", FACT, "t3"),
            _block("create_file", FILE, "t4"),
        ),
        _END,
    )
    await think_loop.run_think(None, "morning", None, None)
    assert [(r["tool"], r["status"]) for r in memory_record.rows] == [
        ("get_email", "done"),
        ("web_search", "held"),
        ("memory_update", "held"),
        ("create_file", "held"),
    ]
    assert len(memory_record.holds) == 3
    assert gateway.await_count == 1
    assert len({r["run_id"] for r in memory_record.rows}) == 1


async def test_think_does_not_hold_in_the_batch_that_reads(
    think_env, gateway, offline, memory_record
):
    """In the same batch as get_email, nothing is held."""
    think_env(
        _reply(
            "tool_use",
            _block("get_email", INBOX, "t1"),
            _block("web_search", SEARCH, "t2"),
            _block("memory_update", FACT, "t3"),
            _block("create_file", FILE, "t4"),
        ),
        _END,
    )
    await think_loop.run_think(None, "morning", None, None)
    assert sorted((r["tool"], r["status"]) for r in memory_record.rows) == [
        ("create_file", "done"),
        ("get_email", "done"),
        ("memory_update", "done"),
        ("web_search", "done"),
    ]
    assert gateway.await_count == 3
    assert len(memory_record.taint_queries) == 1


async def test_think_still_runs_a_read_and_a_self_write_when_tainted(
    think_env, gateway, offline, memory_record
):
    """After get_email, a later get_events (read) and create_task (self) run."""
    think_env(
        _reply("tool_use", _block("get_email", INBOX, "t1")),
        _reply(
            "tool_use",
            _block("get_events", {}, "t2"),
            _block("create_task", TASK, "t3"),
        ),
        _END,
    )
    await think_loop.run_think(None, "morning", None, None)
    assert memory_record.holds == []
    assert gateway.await_count == 3


async def test_a_cached_outside_read_still_taints_its_run(
    think_env, gateway, offline, memory_record
):
    """A get_email answered from the tool cache in a second run still taints that run."""
    read = _reply("tool_use", _block("get_email", INBOX, "t1"))
    think_env(read, _END)
    await think_loop.run_think(None, "morning", None, None)
    think_env(
        _reply("tool_use", _block("get_email", INBOX, "t1")),
        _reply("tool_use", _block("web_search", SEARCH, "t2")),
        _END,
    )
    await think_loop.run_think(None, "morning", None, None)
    assert gateway.await_count == 1
    assert [(r["tool"], r["status"]) for r in memory_record.rows[-2:]] == [
        ("get_email", "done"),
        ("web_search", "held"),
    ]


async def test_a_held_outside_read_does_not_taint_its_run(
    strict_line, gateway, offline, memory_record
):
    """A taints call that was held never ran, so a later fetch_url in the run is not held."""
    ctx = ToolContext("automation", str(SID), "run-1", True)
    held = await tools.execute_tool("ingest_url", PAGE, ctx)
    assert held.status == "held"
    tainted = await store.run_tainted("run-1", str(SID))
    assert tainted is False
    after = ToolContext("automation", str(SID), "run-1", True, tainted=tainted)
    ran = await tools.execute_tool("fetch_url", PAGE, after)
    assert ran.status == "success"
    assert [(r["tool"], r["status"]) for r in memory_record.rows] == [
        ("ingest_url", "held"),
        ("fetch_url", "done"),
    ]


async def test_a_tainted_egress_call_is_held_and_recorded_tainted(gateway, memory_record):
    """execute_tool holds a tainted think web_search; the row and the payload both say tainted."""
    result = await tools.execute_tool("web_search", SEARCH, _tainted("think"))
    assert result.status == "held"
    gateway.assert_not_awaited()
    [row] = memory_record.rows
    assert (row["status"], row["decision"], row["tainted"]) == ("held", "pause", True)
    [approval] = memory_record.approvals.values()
    assert approval["payload"]["tainted"] is True


async def test_an_untainted_egress_read_runs_and_is_recorded_untainted(
    gateway, offline, memory_record
):
    """An untainted think web_search runs, and its row says tainted false."""
    result = await tools.execute_tool("web_search", SEARCH, THINK)
    assert result.status == "success"
    assert [(r["status"], r["tainted"]) for r in memory_record.rows] == [("done", False)]


async def test_a_tainted_chat_egress_call_is_refused_without_an_approval(gateway, memory_record):
    """A tainted chat fetch_url is a pause: it does not run without an approval."""
    result = await tools.execute_tool("fetch_url", PAGE, _tainted("chat"))
    assert result.status == "error" and result.content.startswith("Not run")
    gateway.assert_not_awaited()
    assert [(r["decision"], r["tainted"]) for r in memory_record.rows] == [("pause", True)]


def test_check_call_passes_the_taint_and_the_egress_flag(monkeypatch):
    """check_call hands decide the ctx's taint and the tool's egress flag."""
    seen = []

    def spy(call):
        seen.append(call)
        return Decision("allow")

    monkeypatch.setattr(tools, "decide", spy)
    tools.check_call("fetch_url", PAGE, _tainted("chat"))
    tools.check_call("create_event", EVENT, CHAT)
    assert (seen[0].egress, seen[0].tainted) == (True, True)
    assert (seen[1].egress, seen[1].tainted) == (False, False)


def test_check_call_pauses_tainted_egress_and_allows_it_untainted():
    """check_call pauses a tainted fetch_url with the egress reason; untainted, it allows."""
    assert tools.check_call("fetch_url", PAGE, _tainted("chat")) == Decision(
        "pause", "fetch_url sends data out and this run read outside content"
    )
    assert tools.check_call("fetch_url", PAGE, CHAT).verdict == "allow"


@pytest.mark.parametrize(
    "tool", ["memory_update", "create_automation", "update_automation", "send_to_device"]
)
def test_check_call_pauses_memory_and_automation_writes_in_a_tainted_chat(tool):
    """In a tainted chat, memory_update, both automation writes and send_to_device pause."""
    assert tools.check_call(tool, {}, _tainted("chat")) == Decision(
        "pause", f"{tool} in a run that read outside content"
    )
    assert tools.check_call(tool, {}, CHAT).verdict == "allow"


async def test_a_tainted_notification_is_downgraded_in_the_call_and_the_record(
    gateway, memory_record
):
    """With a tainted ctx, send_notification dispatches and records the same downgraded args."""
    result = await tools.execute_tool("send_notification", NOTE, _tainted("chat"))
    assert result.status == "success"
    sent = gateway.await_args.kwargs["json"]
    assert sent == tools.downgrade_notification(NOTE)
    assert set(sent) <= NOTE_FIELDS and sent != NOTE
    assert [r["args"] for r in memory_record.rows] == [sent]


async def test_a_tainted_alert_with_an_attachment_reaches_the_gateway_downgraded(
    gateway, memory_record
):
    """A tainted alert loses its priority, attachment and extra keys before dispatch."""
    await tools.execute_tool("send_notification", DEPLOY_ALERT, _tainted("think"))
    sent = gateway.await_args.kwargs["json"]
    assert set(sent) <= NOTE_FIELDS and sent["priority"] == 0
    assert "QUJDREVG" not in json.dumps(sent)
    assert [r["args"] for r in memory_record.rows] == [sent]


@pytest.mark.parametrize("args", [NOTE, DEPLOY_ALERT])
async def test_an_untainted_notification_keeps_its_args(gateway, memory_record, args):
    """Without taint, send_notification dispatches and records its args as given."""
    result = await tools.execute_tool("send_notification", args, CHAT)
    assert result.status == "success"
    assert gateway.await_args.kwargs["json"] == args
    assert [r["args"] for r in memory_record.rows] == [args]


def _folded(args: dict) -> list[str]:
    return tools.downgrade_notification(args)["message"].splitlines()


def test_downgrade_keeps_only_title_message_and_priority():
    """The result has no key outside the allow-list, and the rest of NOTE is in the message."""
    out = tools.downgrade_notification(NOTE)
    assert set(out) <= NOTE_FIELDS
    assert (out["title"], out["priority"]) == ("t", 0)
    assert out["message"].startswith("m")
    lines = out["message"].splitlines()
    for line in ("url: hxxps://example.com", "url_title: link", "document: doc"):
        assert line in lines


@pytest.mark.parametrize(
    ("key", "value", "line"),
    [
        ("url", "u", "url: u"),
        ("url_title", "t", "url_title: t"),
        ("document", "d", "document: d"),
        ("kind", "deploy_failed", "kind: deploy_failed"),
        ("refs", {"a": 1}, "refs: {'a': 1}"),
        ("attachment_type", "text/plain", "attachment_type: text/plain"),
        ("unknown", 5, "unknown: 5"),
    ],
)
def test_downgrade_folds_every_other_key_into_the_message(key, value, line):
    """Any key outside the allow-list becomes a key: value line, with the value through str()."""
    out = tools.downgrade_notification({"title": "x", "message": "m", key: value})
    assert set(out) <= NOTE_FIELDS
    assert out["message"].startswith("m")
    assert line in out["message"].splitlines()


def test_downgrade_folds_in_sorted_key_order():
    """The folded lines follow sorted key order whatever order the args came in."""
    args = {"url": "u", "kind": "k", "message": "m", "refs": "r", "document": "d"}
    assert _folded(args)[-4:] == ["document: d", "kind: k", "refs: r", "url: u"]


def test_downgrade_withholds_an_attachment():
    """attachment_base64 is dropped, its content appears nowhere, and a line says withheld."""
    out = tools.downgrade_notification({"message": "m", "attachment_base64": "QUJDREVG"})
    assert set(out) <= NOTE_FIELDS
    assert "QUJDREVG" not in json.dumps(out)
    lines = out["message"].splitlines()
    assert "attachment: withheld" in lines
    assert not any(line.startswith("attachment_base64") for line in lines)


@pytest.mark.parametrize(
    ("priority", "expected"),
    [(2, 0), (1, 0), (0, 0), (-1, -1), (-2, -2), ("high", 0), (1.5, 0), (None, 0)],
)
def test_downgrade_clamps_priority_to_zero_at_most(priority, expected):
    """A tainted notification never outranks normal; a priority that is no integer becomes 0."""
    out = tools.downgrade_notification({"title": "t", "message": "m", "priority": priority})
    assert out["priority"] == expected


@pytest.mark.parametrize("priority", [0, -1, -2, None])
def test_downgrade_leaves_a_plain_notification_unchanged(priority):
    """With only title, message and a priority of 0 or below, the args come back as they were."""
    args = {"title": "t", "message": "m"}
    if priority is not None:
        args["priority"] = priority
    assert tools.downgrade_notification(args) == args


def test_downgrade_defangs_urls_in_the_message_and_the_folded_values():
    """http:// and https:// become hxxp:// and hxxps:// in any case, in both places."""
    out = tools.downgrade_notification(
        {"message": "see HTTPS://a.example and http://b.example", "url": "Http://c.example"}
    )["message"]
    assert not re.search(r"(?i)https?://", out)
    assert len(re.findall(r"(?i)hxxps?://", out)) == 3
    plain = tools.downgrade_notification({"message": "go to https://a.example"})["message"]
    assert not re.search(r"(?i)https?://", plain) and "hxxps://a.example" in plain


def test_downgrade_cuts_the_message_to_1024_ending_in_an_ellipsis():
    """A message longer than 1024 characters after folding is cut to 1024 and ends in …."""
    cut = tools.downgrade_notification({"message": "x" * 2000, "url": "u"})["message"]
    assert len(cut) == 1024 and cut.endswith("…") and cut.startswith("x" * 1000)
    long_value = tools.downgrade_notification({"message": "m", "document": "d" * 5000})
    assert len(long_value["message"]) == 1024 and long_value["message"].endswith("…")
    fits = tools.downgrade_notification({"message": "x" * 900, "url": "u"})["message"]
    assert len(fits) < 1024 and not fits.endswith("…")


@pytest.mark.parametrize(
    "args",
    [
        {"message": None, "url": "u"},
        {"message": 5, "kind": "k"},
        {"message": {"a": 1}, "kind": "k"},
        {"title": 7, "message": "m", "kind": "k"},
        {"message": "m", "url": 123, "refs": None, "document": ["a", "https://b"]},
        {"message": "m", "priority": "high", "unknown": object()},
        {"message": None},
        {"title": None, "message": 5, "priority": [1]},
    ],
)
def test_downgrade_never_raises_on_a_value_that_is_not_a_string(args):
    """A message, title or field value of any type gives a dict inside the allow-list."""
    out = tools.downgrade_notification(args)
    assert set(out) <= NOTE_FIELDS
    if set(args) - NOTE_FIELDS:
        assert isinstance(out["message"], str)


def test_downgrade_turns_a_deploy_alert_with_an_attachment_into_plain_text():
    """The deploy alert: priority 0, one allow-listed message, defanged, attachment withheld."""
    before = json.loads(json.dumps(DEPLOY_ALERT))
    out = tools.downgrade_notification(DEPLOY_ALERT)
    assert DEPLOY_ALERT == before
    assert set(out) <= NOTE_FIELDS and out["priority"] == 0
    lines = out["message"].splitlines()
    for line in (
        "attachment: withheld",
        "attachment_type: text/plain",
        "kind: deploy_failed",
        "refs: {'url': 'hxxps://x'}",
    ):
        assert line in lines
    assert lines.index("attachment_type: text/plain") < lines.index("kind: deploy_failed")
    assert lines.index("kind: deploy_failed") < lines.index("refs: {'url': 'hxxps://x'}")
    assert "QUJDREVG" not in out["message"] and "https://" not in out["message"]


@pytest.mark.real_record
@pytest.mark.parametrize("function", [store.run_tainted, loop._tool_context])
def test_a_run_id_is_a_string_not_optional(function):
    """run_tainted and _tool_context take run_id: str."""
    assert typing.get_type_hints(function)["run_id"] is str


@pytest.mark.real_record
def test_run_tainted_takes_the_session_that_may_be_unknown():
    """run_tainted takes session_id: str | None."""
    assert typing.get_type_hints(store.run_tainted)["session_id"] == (str | None)


@pytest.mark.real_record
@pytest.mark.parametrize("scalar", [True, False])
async def test_run_tainted_is_one_query_over_the_taints_tools(monkeypatch, scalar):
    """run_tainted asks one statement with the run, the session and every taints tool sorted."""
    pool = StorePool(scalar=scalar)
    monkeypatch.setattr(db, "_pool", pool)
    assert await store.run_tainted("run-1", str(SID)) is scalar
    [(sql, params)] = pool.calls
    assert "FROM change_record" in sql
    assert "status NOT IN ('held', 'denied', 'expired')" in sql
    names = sorted(n for n, c in abilities.CLASSIFICATIONS.items() if c.taints)
    assert "run-1" in params and str(SID) in params and names in params
    assert {"get_email", "fetch_url", "ingest_url", "search_knowledge_base"} <= set(names)
    assert "create_event" not in names


@pytest.mark.real_record
async def test_run_tainted_fails_closed(monkeypatch, caplog):
    """When the query fails, the run counts as tainted and the failure is logged."""
    monkeypatch.setattr(db, "_pool", StorePool(fail=True))
    with caplog.at_level(logging.WARNING):
        assert await store.run_tainted("run-1", str(SID)) is True
    assert any(r.levelno >= logging.WARNING for r in caplog.records)


def _param_for(sql: str, params: tuple, column: str):
    head, values = sql.split(" VALUES ")
    columns = [c.strip() for c in head.split("(", 1)[1].split(")")[0].split(",")]
    cell = values.lstrip("(").split(")")[0].split(",")[columns.index(column)]
    return params[int(re.search(r"\$(\d+)", cell).group(1)) - 1]


@pytest.mark.real_record
@pytest.mark.parametrize("tainted", [True, False])
async def test_open_row_writes_the_taint(monkeypatch, tainted):
    """open_row puts ctx.tainted into the tainted column."""
    pool = StorePool()
    monkeypatch.setattr(db, "_pool", pool)
    ctx = ToolContext("think", str(SID), "run-1", False, tainted=tainted)
    await store.open_row(ctx, "fetch_url", PAGE, classification("fetch_url"), Decision("allow"))
    [(sql, params)] = pool.calls
    assert _param_for(sql, params, "tainted") is tainted


@pytest.mark.real_record
@pytest.mark.parametrize("tainted", [True, False])
async def test_hold_writes_the_taint_to_the_row_and_the_payload(monkeypatch, tainted):
    """hold writes ctx.tainted to the held row and to the approval payload."""
    pool = StorePool()
    monkeypatch.setattr(db, "_pool", pool)
    ctx = ToolContext("think", str(SID), "run-1", False, tainted=tainted)
    pause = Decision("pause", "r")
    await store.hold(ctx, "fetch_url", PAGE, classification("fetch_url"), pause)
    [(_, _), (_, _), (sql1, params1), (sql2, params2), (_, _)] = pool.calls
    assert _param_for(sql2, params2, "tainted") is tainted
    payload = next(p for p in params1 if isinstance(p, str) and p.startswith("{"))
    assert json.loads(payload)["tainted"] is tainted


def test_held_payload_carries_the_taint():
    """held_payload says tainted for a tainted ctx."""
    payload = store.held_payload(_tainted("think"), "fetch_url", PAGE, Decision("pause", "r"))
    assert payload["tainted"] is True


async def test_release_runs_a_tainted_held_call_under_its_taint(
    gateway, offline, memory_record, holds
):
    """Releasing a tainted hold runs it once, with the taint in its row and its pause approved."""
    await tools.execute_tool("web_search", SEARCH, _tainted("think"))
    result = await _approve(memory_record, holds, _the_one_approval(memory_record))
    assert result.status == "success"
    gateway.assert_awaited_once()
    released, ran = memory_record.rows
    assert released["status"] == "released"
    assert (ran["status"], ran["decision"], ran["tainted"]) == ("done", "pause", True)


async def test_release_of_a_payload_without_a_taint_runs_untainted(
    strict_line, gateway, memory_record, holds
):
    """An approval payload from before taint existed releases as an untainted call."""
    await tools.execute_tool("create_file", FILE, THINK)
    approval_id = _the_one_approval(memory_record)
    memory_record.approvals[approval_id]["payload"].pop("tainted", None)
    result = await _approve(memory_record, holds, approval_id)
    assert result.status == "success"
    released, ran = memory_record.rows
    assert ran["tainted"] is False


async def test_a_think_taint_lasts_the_reading_run_and_the_next_two(
    think_env, gateway, offline, memory_record
):
    """After a run that read email, the same context holds web_search in its next two runs."""
    think_env(_reply("tool_use", _block("get_email", INBOX, "t1")), _END)
    await think_loop.run_think(None, "morning", None, None)
    for page in range(3):
        search = _block("web_search", {"query": f"q{page}"}, "t2")
        think_env(_reply("tool_use", search), _END)
        await think_loop.run_think(None, "morning", None, None)
    assert [(r["tool"], r["status"]) for r in memory_record.rows] == [
        ("get_email", "done"),
        ("web_search", "held"),
        ("web_search", "held"),
        ("web_search", "done"),
    ]
    assert len({r["run_id"] for r in memory_record.rows}) == 4
    assert len({r["session_id"] for r in memory_record.rows}) == 1


async def test_a_think_knowledge_base_read_taints_the_run(
    think_env, gateway, offline, memory_record
):
    """After search_knowledge_base, a later web_search in the run is held."""
    think_env(
        _reply("tool_use", _block("search_knowledge_base", {"query": "q"}, "t1")),
        _reply("tool_use", _block("web_search", SEARCH, "t2")),
        _END,
    )
    await think_loop.run_think(None, "morning", None, None)
    assert [(r["tool"], r["status"]) for r in memory_record.rows] == [
        ("search_knowledge_base", "done"),
        ("web_search", "held"),
    ]


def test_every_default_untrusted_content_tool_taints():
    """Each tool whose output is wrapped as untrusted content is a taints tool."""
    names = Settings.model_fields["untrusted_content_tools"].default
    assert names
    for name in names:
        found = classification(name)
        assert found is not None and found.taints, name


def test_continue_job_is_egress_and_pauses_in_a_tainted_chat(monkeypatch):
    """continue_job sends model-written text to a worker with web access, so taint pauses it."""
    monkeypatch.setattr(settings, "autonomy_line_strict", False)
    assert classification("continue_job").egress is True
    assert tools.check_call("continue_job", {}, _tainted("chat")) == Decision(
        "pause", "continue_job sends data out and this run read outside content"
    )
    assert tools.check_call("continue_job", {}, CHAT).verdict == "allow"
