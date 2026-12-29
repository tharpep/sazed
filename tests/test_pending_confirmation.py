"""Confirming a sensitive chat action (plans/10 P4.2): code decides, never a model, and only an
unqualified yes runs it. The replies below include the ones the old prefix regex wrongly ran."""

import json
import re
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.agent import loop
from app.config import settings
from tests.test_conversational_cards import FakeStream, _response, _tool_use

SID = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
DESK = "console:desk"
PIXEL = "display:pixel"
MIGRATION = Path(__file__).parent.parent / "app" / "migrations" / "045_pending_action_device.sql"


class FakePool:
    def __init__(self, rows):
        self.rows, self.statements, self.calls = rows, [], []

    async def execute(self, sql, *args):
        self.statements.append(sql)
        self.calls.append((sql, args))

    async def fetch(self, sql, *args):
        return self.rows


def _asked(device: str | None, vmid: int = 1) -> dict:
    return {
        "id": uuid.uuid4(),
        "tool_name": "restart_container",
        "tool_input": json.dumps({"id": vmid}),
        "device": device,
        "run_id": "run-1",
        "tainted": False,
    }


@pytest.fixture
def ran(monkeypatch):
    calls = []

    async def fake_execute_tool(name, tool_input, ctx):
        calls.append((name, tool_input))
        return SimpleNamespace(content="done", status="success", error=None, duration_ms=1)

    def no_model():
        raise AssertionError("a model must not decide a confirmation")

    monkeypatch.setattr(loop, "execute_tool", fake_execute_tool)
    monkeypatch.setattr(loop, "get_client", no_model)
    return calls


@pytest.fixture
def pending(ran):
    return FakePool([_asked(DESK)]), ran


def _rejected(pool: FakePool) -> bool:
    return any("status = 'rejected'" in sql for sql in pool.statements)


def _confirmed(pool: FakePool) -> bool:
    return any("status = 'confirmed'" in sql for sql in pool.statements)


@pytest.mark.parametrize(
    "reply",
    ["yes", "Yes.", "yes please", "Yeah", "yep", "y", "ok", "okay!", "sure", "confirm", "confirmed",
     "do it", "go ahead", "go ahead, thanks", "Approved", "proceed", "sounds good", "  YES  "],
)  # fmt: skip
async def test_a_plain_yes_runs_the_action(pending, reply):
    pool, ran = pending
    assert await loop._handle_pending_actions(pool, SID, reply, DESK) == "Confirmed. done"
    assert ran == [("restart_container", {"id": 1})]
    assert not _rejected(pool)


@pytest.mark.parametrize(
    "reply", ["no", "No.", "nope", "cancel", "stop", "never mind", "Nevermind!"]
)
async def test_a_plain_no_cancels_with_no_turn(pending, reply):
    pool, ran = pending
    assert await loop._handle_pending_actions(pool, SID, reply, DESK) == "Action cancelled."
    assert ran == [] and _rejected(pool)


@pytest.mark.parametrize(
    "reply",
    [
        "go ahead and delete the other one instead",
        "yes but change the title first",
        "yes, wait, not that one",
        "do it tomorrow",
        "confirm nothing yet",
        "approved? what does that mean",
        "yes?",
        "ok but first check the backup",
        "sure, after lunch",
        "yeah no",
        "don't do it",
        "what would that do?",
        "No, keep it.",
    ],
)
async def test_anything_else_cancels_and_goes_on_to_the_agent(pending, reply):
    pool, ran = pending
    assert await loop._handle_pending_actions(pool, SID, reply, DESK) is None
    assert ran == [] and _rejected(pool)


async def test_nothing_pending_changes_nothing(ran):
    pool = FakePool([])
    assert await loop._handle_pending_actions(pool, SID, "yes", DESK) is None
    assert ran == [] and not _rejected(pool)


@pytest.mark.parametrize(
    ("reply", "answer"),
    [
        ("yes", loop._ASKED_ELSEWHERE),
        ("no", "Action cancelled."),
        ("what is the weather?", None),
    ],
)
@pytest.mark.parametrize("reply_from", [PIXEL, None])
async def test_a_reply_from_another_device_cancels_and_never_runs(
    pending, reply, answer, reply_from
):
    pool, ran = pending
    assert await loop._handle_pending_actions(pool, SID, reply, reply_from) == answer
    assert ran == [] and _rejected(pool) and not _confirmed(pool)


async def test_a_confirmation_expires_whatever_device_the_next_message_comes_from(pending):
    pool, _ = pending
    await loop._handle_pending_actions(pool, SID, "hello", PIXEL)
    assert [args for sql, args in pool.calls if "status = 'expired'" in sql] == [(SID,)]


@pytest.mark.parametrize("reply_from", [DESK, PIXEL, None])
async def test_a_confirmation_asked_with_no_device_is_answered_from_any(ran, reply_from):
    pool = FakePool([_asked(None)])
    assert await loop._handle_pending_actions(pool, SID, "yes", reply_from) == "Confirmed. done"
    assert ran == [("restart_container", {"id": 1})]

    pool = FakePool([_asked(None)])
    assert await loop._handle_pending_actions(pool, SID, "no", reply_from) == "Action cancelled."
    assert _rejected(pool)


async def test_a_yes_runs_only_what_its_own_device_asked(ran):
    desk, pixel = _asked(DESK, 1), _asked(PIXEL, 2)
    pool = FakePool([desk, pixel])
    assert await loop._handle_pending_actions(pool, SID, "yes", PIXEL) == "Confirmed. done"
    assert ran == [("restart_container", {"id": 2})]
    confirmed = [args for sql, args in pool.calls if "status = 'confirmed'" in sql]
    assert confirmed == [(pixel["id"],)]
    rejected = [args for sql, args in pool.calls if "status = 'rejected'" in sql]
    assert rejected == [([desk["id"]],)]


async def test_a_no_cancels_what_every_device_asked(ran):
    desk, pixel = _asked(DESK, 1), _asked(PIXEL, 2)
    pool = FakePool([desk, pixel])
    assert await loop._handle_pending_actions(pool, SID, "no", DESK) == "Action cancelled."
    rejected = [args for sql, args in pool.calls if "status = 'rejected'" in sql]
    assert rejected == [([desk["id"], pixel["id"]],)]
    assert ran == []


@pytest.mark.parametrize(
    ("status", "says"),
    [
        ("success", "Done."),
        ("held", "That needs your approval first."),
        ("error", "I tried, but it didn't work."),
    ],
)
@pytest.mark.parametrize("streamed", [True, False])
async def test_a_confirmed_action_is_spoken_without_its_raw_result(
    monkeypatch, streamed, status, says
):
    pool, saved = FakePool([_asked(DESK, 1), _asked(DESK, 2)]), []

    async def execute_tool(name, tool_input, ctx):
        return SimpleNamespace(content='{"id": 1}', status=status, error=None, duration_ms=1)

    async def noop(*args, **kwargs):
        return None

    async def save(_pool, _sid, role, content):
        saved.append((role, content[0]["text"]))

    async def setup_turn(*args, **kwargs):
        return [], [], []

    monkeypatch.setattr(loop, "execute_tool", execute_tool)
    monkeypatch.setattr(loop, "get_pool", lambda: pool)
    monkeypatch.setattr(loop, "_setup_turn", setup_turn)
    monkeypatch.setattr(loop, "_save_message", save)
    monkeypatch.setattr(loop, "_finalize_turn", noop)

    if streamed:
        async for _ in loop.run_turn_stream(str(SID), "yes", mode="voice", device=DESK):
            pass
    else:
        assert (await loop.run_turn(str(SID), "yes", mode="voice", device=DESK))[1] == says
    assert saved == [("assistant", says)]


class GatedClient:
    """Calls one sensitive tool, then asks for the confirmation."""

    def __init__(self) -> None:
        self.messages = self
        self.replies = [
            _response("tool_use", _tool_use("restart_container", {"vmid": 104})),
            _response("end_turn", SimpleNamespace(type="text", text="Say yes to confirm.")),
        ]

    async def create(self, **kwargs):
        return self.replies.pop(0)

    def stream(self, **kwargs):
        return FakeStream(self.replies.pop(0))


@pytest.mark.parametrize("streamed", [True, False])
@pytest.mark.parametrize("device", [DESK, None])
@pytest.mark.parametrize("tainted", [True, False])
async def test_the_gate_stores_the_device_run_and_taint_that_asked(
    monkeypatch, streamed, device, tainted
):
    pool, client, run_ids = FakePool([]), GatedClient(), []

    async def noop(*args, **kwargs):
        return None

    async def setup_turn(*args, **kwargs):
        return [{"role": "user", "content": "restart it"}], [], []

    async def run_tainted(run_id, session_id):
        run_ids.append(run_id)
        return tainted

    monkeypatch.setattr(loop.record_store, "run_tainted", run_tainted)
    monkeypatch.setattr(loop, "get_pool", lambda: pool)
    monkeypatch.setattr(loop, "_setup_turn", setup_turn)
    monkeypatch.setattr(loop, "_save_message", noop)
    monkeypatch.setattr(loop, "_save_assistant", noop)
    monkeypatch.setattr(loop, "_finalize_turn", noop)
    monkeypatch.setattr(loop, "get_client", lambda: client)
    monkeypatch.setattr(settings, "llm_cost_tracking", False)

    if streamed:
        async for _ in loop.run_turn_stream(str(SID), "restart it", device=device):
            pass
    else:
        await loop.run_turn(str(SID), "restart it", device=device)

    parked = [args for sql, args in pool.calls if "INSERT INTO pending_actions" in sql]
    assert len(set(run_ids)) == 1
    assert parked == [
        (SID, "restart_container", json.dumps({"vmid": 104}), device, run_ids[0], tainted)
    ]


def test_the_migration_adds_an_optional_device_and_can_run_twice():
    sql = re.sub(r"--[^\n]*", "", MIGRATION.read_text(encoding="utf-8"))
    assert " ".join(sql.split()) == (
        "ALTER TABLE pending_actions ADD COLUMN IF NOT EXISTS device TEXT;"
    )


async def test_an_edit_rejects_every_pending_confirmation_whatever_its_device(monkeypatch):
    pool = FakePool([])

    async def cutoff(session_id, message_index):
        return None

    monkeypatch.setattr(loop, "get_pool", lambda: pool)
    monkeypatch.setattr(loop, "edit_cutoff", cutoff)
    await loop.truncate_session_from_user_message(str(SID), 0)

    rejects = [(sql, args) for sql, args in pool.calls if "status = 'rejected'" in sql]
    assert len(rejects) == 1
    sql, args = rejects[0]
    assert "device" not in sql and args == (SID,)
