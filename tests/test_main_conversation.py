"""One main conversation (app/agent/conversation.py): the server picks a turn's stretch."""

import asyncio
import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.agent import conversation, idle_sessions, loop, writer
from app.config import settings
from app.jobs import service
from app.routers import chat, conversations
from tests.test_conversational_cards import FakePool, FakeStream, _response

MIGRATION = Path(__file__).parent.parent / "app" / "migrations" / "048_main_conversation.sql"
BRIDGE = uuid.UUID("eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee")


class EchoClient:
    def __init__(self) -> None:
        self.messages = self

    @staticmethod
    def _respond(messages):
        said = "".join(b["text"] for b in messages[-1]["content"] if b.get("type") == "text")
        return _response("end_turn", SimpleNamespace(type="text", text=f"answer {said}"))

    async def create(self, **kwargs):
        return self._respond(kwargs["messages"])

    def stream(self, **kwargs):
        return FakeStream(self._respond(kwargs["messages"]))


@pytest.fixture
def stored(monkeypatch):
    """Turns against an in-memory message table. Returns the (session, role, text) rows."""
    rows: list[tuple[uuid.UUID, str, str]] = []
    gates: dict[str, asyncio.Event] = {}

    def text_of(content) -> str:
        if isinstance(content, str):
            return content
        return "".join(b.get("text", "") for b in content if b.get("type") == "text")

    async def save(pool, sid, role, content):
        await asyncio.sleep(0.001)
        rows.append((sid, role, text_of(content)))

    async def setup_turn(pool, sid, user_message, *args, **kwargs):
        if user_message in gates:
            await gates[user_message].wait()
        await save(pool, sid, "user", user_message)
        return [{"role": "user", "content": user_message}], [], []

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(loop, "get_pool", lambda: FakePool())
    monkeypatch.setattr(loop, "_setup_turn", setup_turn)
    monkeypatch.setattr(loop, "_save_message", save)
    monkeypatch.setattr(loop, "_finalize_turn", noop)
    monkeypatch.setattr(loop, "get_client", lambda: EchoClient())
    monkeypatch.setattr(settings, "llm_cost_tracking", False)
    monkeypatch.setattr(settings, "confirmation_required", False)
    monkeypatch.setattr(writer, "USER_WAIT_S", 2.0)
    return SimpleNamespace(rows=rows, gates=gates)


def past_the_gap(stretch_store, sid: uuid.UUID) -> None:
    quiet = timedelta(hours=settings.stretch_quiet_hours, minutes=1)
    stretch_store.rows[sid]["last_user_at"] = datetime.now(UTC) - quiet


def main_ids(stretch_store) -> list[uuid.UUID]:
    return [sid for sid, r in stretch_store.rows.items() if r["conversation"] == "main"]


async def streamed(session_id: str | None, message: str, **kwargs) -> list[str]:
    return [c async for c in loop.run_turn_stream(session_id, message, **kwargs)]


def session_event(chunks: list[str]) -> str:
    event = next(c for c in chunks if c.startswith("event: session"))
    return json.loads(event.split("data: ", 1)[1])["session_id"]


async def test_no_id_opens_a_stretch_and_the_next_message_continues_it(stored, stretch_store):
    first, answer = await loop.run_turn(None, "A")
    assert answer == "answer A"
    assert main_ids(stretch_store) == [uuid.UUID(first)]

    chunks = await streamed(None, "B")
    assert session_event(chunks) == first
    assert main_ids(stretch_store) == [uuid.UUID(first)]
    assert [(str(s), role, t) for s, role, t in stored.rows] == [
        (first, "user", "A"),
        (first, "assistant", "answer A"),
        (first, "user", "B"),
        (first, "assistant", "answer B"),
    ]


@pytest.mark.parametrize("streaming", [True, False])
async def test_after_the_gap_the_message_opens_a_new_stretch_and_is_answered_there(
    stored, stretch_store, streaming
):
    old, _ = await loop.run_turn(None, "A")
    past_the_gap(stretch_store, uuid.UUID(old))

    if streaming:
        chunks = await streamed(old, "C")
        new = session_event(chunks)
        assert any("answer C" in c for c in chunks)
    else:
        new, answer = await loop.run_turn(old, "C")
        assert answer == "answer C"

    assert new != old
    assert main_ids(stretch_store) == [uuid.UUID(old), uuid.UUID(new)]
    closed = stretch_store.rows[uuid.UUID(old)]
    assert closed["closed_at"] is not None and closed["closed_by"] == "gap"
    stretch = uuid.UUID(new)
    assert stored.rows[-2:] == [(stretch, "user", "C"), (stretch, "assistant", "answer C")]


async def test_two_messages_at_once_across_the_boundary_share_one_new_stretch(
    stored, stretch_store
):
    """Pins the pick under conversation.LEASE_ID: keyed per stretch, both turns read the old
    stretch as past the gap and each opens its own. Relies on MemoryStretchStore.newest
    yielding after its read, as a database round trip does."""
    old, _ = await loop.run_turn(None, "A")
    past_the_gap(stretch_store, uuid.UUID(old))

    (a, _), (b, _) = await asyncio.gather(
        loop.run_turn(None, "B", device="desk"), loop.run_turn(old, "C", device="phone")
    )
    assert a == b != old
    assert main_ids(stretch_store) == [uuid.UUID(old), uuid.UUID(a)]


async def test_the_id_of_a_closed_stretch_runs_in_the_open_one(stored, stretch_store):
    old, _ = await loop.run_turn(None, "A")
    past_the_gap(stretch_store, uuid.UUID(old))
    new, _ = await loop.run_turn(None, "B")

    again, answer = await loop.run_turn(old, "C")
    assert again == new and answer == "answer C"
    assert session_event(await streamed(old, "D")) == new
    assert {sid for sid, _, _ in stored.rows[2:]} == {uuid.UUID(new)}


async def test_a_session_outside_the_main_conversation_is_left_alone(
    stored, stretch_store, monkeypatch
):
    """Pins rule 2: the ask_sazed bridge's fixed id and an automation run keep their own
    sessions and their own lease keys."""
    held: list[uuid.UUID] = []
    real_hold = writer.hold

    def spy_hold(lease, *args, **kwargs):
        held.append(lease.session_id)
        return real_hold(lease, *args, **kwargs)

    monkeypatch.setattr(writer, "hold", spy_hold)
    bridge, answer = await loop.run_turn(str(BRIDGE), "hi")
    run, _ = await loop.run_turn(None, "check", session_type="automation", by_sazed=True)

    assert bridge == str(BRIDGE) and answer == "answer hi"
    assert run != str(BRIDGE)
    assert held == [BRIDGE, uuid.UUID(run)]
    assert conversation.LEASE_ID not in held
    assert main_ids(stretch_store) == []


async def test_a_main_turn_holds_the_conversation_lease_not_the_stretch(
    stored, stretch_store, lease_store
):
    """Pins rule 3: turns in two stretches still never run side by side."""
    stored.gates["B"] = asyncio.Event()
    turn = asyncio.create_task(loop.run_turn(None, "B"))
    await asyncio.sleep(0.05)
    assert list(lease_store.rows) == [conversation.LEASE_ID]
    stored.gates["B"].set()
    await asyncio.wait_for(turn, 5)
    assert lease_store.rows == {}


async def closed_and_open(stretch_store) -> tuple[str, str]:
    old, _ = await loop.run_turn(None, "seed old")
    past_the_gap(stretch_store, uuid.UUID(old))
    new, _ = await loop.run_turn(None, "seed new")
    return old, new


def named(which: str, old: str, new: str) -> str:
    return {"open": new, "closed": old}[which]


async def within(awaitable):
    return await asyncio.wait_for(awaitable, 5)


@pytest.mark.parametrize("second_names", ["open", "closed"])
async def test_a_same_device_message_cancels_the_main_turn_whatever_stretch_it_names(
    stored, stretch_store, second_names
):
    """Pins conversation.lease on the main route: keyed per stretch, the second message never
    reaches the running turn and the first hangs on its gate."""
    old, new = await closed_and_open(stretch_store)
    stored.gates["A"] = asyncio.Event()
    first = asyncio.create_task(loop.run_turn(new, "A", device="pixel"))
    await asyncio.sleep(0.05)

    ran_in, answer = await within(loop.run_turn(named(second_names, old, new), "B", device="pixel"))
    assert (ran_in, answer) == (new, "answer B")
    assert await within(first) == (new, loop.STOPPED_TEXT["superseded"])
    assert ("user", "A") not in [(role, t) for _, role, t in stored.rows]


@pytest.mark.parametrize("second_names", ["open", "closed"])
async def test_another_devices_message_waits_behind_the_main_turn_whatever_stretch_it_names(
    stored, stretch_store, second_names
):
    """Pins conversation.lease on the main route: keyed per stretch, the second message runs
    beside the first instead of waiting."""
    old, new = await closed_and_open(stretch_store)
    stored.gates["A"] = asyncio.Event()
    first = asyncio.create_task(loop.run_turn(new, "A", device="desk"))
    await asyncio.sleep(0.05)
    second = asyncio.create_task(loop.run_turn(named(second_names, old, new), "B", device="phone"))
    await asyncio.sleep(0.05)
    assert not second.done()
    assert ("user", "B") not in [(role, t) for _, role, t in stored.rows]

    stored.gates["A"].set()
    assert await within(first) == (new, "answer A")
    assert await within(second) == (new, "answer B")
    stretch = uuid.UUID(new)
    assert stored.rows[-4:] == [
        (stretch, "user", "A"),
        (stretch, "assistant", "answer A"),
        (stretch, "user", "B"),
        (stretch, "assistant", "answer B"),
    ]


@pytest.mark.parametrize("asked_as", ["session", "claude"])
async def test_a_job_note_from_an_older_stretch_waits_for_the_turn_in_the_newer_one(
    stored, stretch_store, monkeypatch, asked_as
):
    """Pins the main lease in service._post_to_session: keyed on the asking stretch, the note
    lands in the newer stretch in the middle of the running turn."""
    old, new = await closed_and_open(stretch_store)

    class NotePool:
        async def execute(self, sql, sid, content):
            stored.rows.append((sid, "note", json.loads(content)[0]["text"]))

    monkeypatch.setattr(service, "get_pool", lambda: NotePool())
    job = finished_job(old) | {"requested_by": f"{asked_as}:{old}"}
    stored.gates["A"] = asyncio.Event()
    turn = asyncio.create_task(loop.run_turn(new, "A", device="desk"))
    await asyncio.sleep(0.05)
    note = asyncio.create_task(service._post_to_session(job))
    await asyncio.sleep(0.05)
    assert not note.done()
    assert [r for r in stored.rows if r[1] == "note"] == []

    stored.gates["A"].set()
    await within(turn)
    await within(note)
    stretch = uuid.UUID(new)
    assert stored.rows[-3:] == [
        (stretch, "user", "A"),
        (stretch, "assistant", "answer A"),
        (stretch, "note", service.session_note(job)),
    ]


async def test_fresh_start_closes_the_stretch_and_the_next_message_opens_one(stored, stretch_store):
    old, _ = await loop.run_turn(None, "A")

    assert await conversation.fresh_start("desk") == uuid.UUID(old)
    row = stretch_store.rows[uuid.UUID(old)]
    assert row["closed_by"] == "fresh" and row["closed_at"] is not None
    assert main_ids(stretch_store) == [uuid.UUID(old)]
    assert await conversation.fresh_start("desk") is None

    new, _ = await loop.run_turn(None, "B")
    assert new != old
    assert main_ids(stretch_store) == [uuid.UUID(old), uuid.UUID(new)]


async def test_a_stretch_closed_by_fresh_start_is_still_due_for_idle_processing(
    stored, stretch_store, monkeypatch
):
    """Pins idle_sessions._due_sessions: a filter on closed_at or conversation there would
    leave a closed stretch's facts unlearned."""
    old, _ = await loop.run_turn(None, "A")
    await conversation.fresh_start(None)
    row = stretch_store.rows[uuid.UUID(old)]
    assert row["session_type"] == "chat" and row["processed_at"] is None

    queries: list[str] = []

    class QueryPool:
        async def fetch(self, sql, *args):
            queries.append(sql)
            return []

    monkeypatch.setattr(idle_sessions, "get_pool", lambda: QueryPool())
    await idle_sessions._due_sessions()
    assert "session_type = 'chat'" in queries[0]
    assert "closed" not in queries[0] and "conversation" not in queries[0]


@pytest.fixture
def notes(monkeypatch):
    written: list[tuple[uuid.UUID, str]] = []

    class NotePool:
        async def execute(self, sql, sid, content):
            written.append((sid, json.loads(content)[0]["text"]))

    monkeypatch.setattr(service, "get_pool", lambda: NotePool())
    return written


def finished_job(asked_in: str) -> dict:
    return {
        "id": "job1",
        "title": "look it up",
        "kind": "research",
        "status": "succeeded",
        "requested_by": f"session:{asked_in}",
        "meta": {},
    }


async def test_a_job_note_lands_in_the_newest_stretch_and_opens_none(stored, stretch_store, notes):
    sid, _ = await loop.run_turn(None, "A")
    asked_at = stretch_store.rows[uuid.UUID(sid)]["last_user_at"]

    await service._post_to_session(finished_job(sid))
    assert notes == [(uuid.UUID(sid), service.session_note(finished_job(sid)))]
    assert stretch_store.rows[uuid.UUID(sid)]["last_user_at"] == asked_at
    assert main_ids(stretch_store) == [uuid.UUID(sid)]

    await conversation.fresh_start(None)
    await service._post_to_session(finished_job(sid))
    assert notes[-1][0] == uuid.UUID(sid)
    assert main_ids(stretch_store) == [uuid.UUID(sid)]


async def test_a_job_that_finishes_after_a_rollover_writes_to_the_new_stretch(
    stored, stretch_store, notes
):
    old, _ = await loop.run_turn(None, "A")
    past_the_gap(stretch_store, uuid.UUID(old))
    new, _ = await loop.run_turn(None, "B")

    await service._post_to_session(finished_job(old))
    assert [sid for sid, _ in notes] == [uuid.UUID(new)]


async def test_a_job_note_for_a_session_outside_the_main_conversation_is_unchanged(
    stretch_store, notes
):
    await service._post_to_session(finished_job(str(BRIDGE)))
    assert [sid for sid, _ in notes] == [BRIDGE]
    assert main_ids(stretch_store) == []


@pytest.fixture
def api():
    app = FastAPI()
    app.include_router(chat.router, prefix="/chat")
    app.include_router(conversations.router, prefix="/conversations")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_an_edit_on_a_closed_stretch_is_refused(stored, stretch_store, api, monkeypatch):
    old, _ = await loop.run_turn(None, "A")
    await conversation.fresh_start(None)

    async def cutoff(session_id, message_index):
        return datetime.now(UTC)

    monkeypatch.setattr(chat, "edit_cutoff", cutoff)
    body = {"session_id": old, "message_index": 0, "message": "A2"}
    for path in ("/chat/edit", "/chat/edit/stream"):
        reply = await api.post(path, json=body)
        assert reply.status_code == 409
        assert reply.json()["detail"] == conversation.CLOSED_TEXT
    with pytest.raises(conversation.StretchClosed):
        await loop.run_turn(old, "A2", edit_index=0)
    chunks = await streamed(old, "A2", edit_index=0)
    assert chunks == [
        f"event: error\ndata: {json.dumps({'message': conversation.CLOSED_TEXT})}\n\n"
    ]
    assert [t for _, role, t in stored.rows if role == "user"] == ["A"]


async def test_an_edit_on_the_open_stretch_runs_there(stored, stretch_store, monkeypatch):
    sid, _ = await loop.run_turn(None, "A")
    cut: list[tuple[str, int]] = []

    async def truncate(session_id, message_index):
        cut.append((session_id, message_index))

    monkeypatch.setattr(loop, "truncate_session_from_user_message", truncate)
    again, answer = await loop.run_turn(sid, "A2", edit_index=0)
    assert (again, answer) == (sid, "answer A2")
    assert cut == [(sid, 0)]


async def test_fresh_start_route(stored, stretch_store, api):
    assert (await api.post("/conversations/fresh", json={"device": "desk"})).json() == {
        "session_id": None
    }
    sid, _ = await loop.run_turn(None, "A")
    assert (await api.post("/conversations/fresh")).json() == {"session_id": sid}


async def test_current_conversation(stored, stretch_store, api, monkeypatch):
    assert (await api.get("/conversations/current")).json() == {
        "session_id": None,
        "open": False,
        "messages": [],
    }

    sid, _ = await loop.run_turn(None, "A")
    history = [{"role": "user", "content": "A", "timestamp": "2026-12-05T10:00:00+00:00"}]

    async def get_session(session_id):
        assert session_id == sid
        return history

    monkeypatch.setattr(conversations, "get_session", get_session)
    body = (await api.get("/conversations/current")).json()
    started = stretch_store.rows[uuid.UUID(sid)]["created_at"].isoformat()
    assert body == {"session_id": sid, "open": True, "started_at": started, "messages": history}

    past_the_gap(stretch_store, uuid.UUID(sid))
    body = (await api.get("/conversations/current")).json()
    assert body["session_id"] == sid and body["open"] is False


def test_the_migration_adds_the_stretch_columns_and_can_run_twice():
    sql = " ".join(re.sub(r"--[^\n]*", "", MIGRATION.read_text(encoding="utf-8")).split())
    for column in (
        "conversation TEXT",
        "closed_at TIMESTAMPTZ",
        "closed_by TEXT",
        "last_user_at TIMESTAMPTZ",
    ):
        assert f"ALTER TABLE sessions ADD COLUMN IF NOT EXISTS {column};" in sql
    assert (
        "CREATE INDEX IF NOT EXISTS sessions_conversation_created ON sessions"
        " (conversation, created_at DESC) WHERE conversation IS NOT NULL;"
    ) in sql
