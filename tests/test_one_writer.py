"""One writer per conversation (app/agent/writer.py): turns and Sazed's notes never interleave."""

import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest

from app.agent import loop, writer
from app.agent.tools import ToolResult
from app.config import settings
from app.jobs import service
from tests.test_conversational_cards import FakePool, FakeStream, _response
from tests.test_history_repair import api_errors, reloaded

SID = uuid.UUID("dddddddd-dddd-dddd-dddd-dddddddddddd")


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content if b.get("type") == "text")


class ScriptedClient:
    """Each turn calls one tool named after its message, then answers once the result is in."""

    def __init__(self) -> None:
        self.messages = self

    def _respond(self, messages):
        content = messages[-1]["content"]
        results = (
            []
            if isinstance(content, str)
            else [b for b in content if b.get("type") == "tool_result"]
        )
        if results:
            tag = results[0]["tool_use_id"].removeprefix("tu_")
            return _response("end_turn", SimpleNamespace(type="text", text=f"answer {tag}"))
        tag = _text_of(content)
        tool = SimpleNamespace(type="tool_use", id=f"tu_{tag}", name="slow_tool", input={"t": tag})
        return _response("tool_use", tool)

    async def create(self, **kwargs):
        return self._respond(kwargs["messages"])

    def stream(self, **kwargs):
        return FakeStream(self._respond(kwargs["messages"]))


@pytest.fixture
def env(monkeypatch):
    """Turns against an in-memory message table. Returns (rows, gates, started)."""
    rows: list[tuple[str, object]] = []
    gates: dict[str, asyncio.Event] = {}
    started: dict[str, asyncio.Event] = {}

    async def save(pool, sid, role, content):
        # A real insert waits on the database, which is where two writers would interleave.
        await asyncio.sleep(0.001)
        rows.append((role, json.loads(json.dumps(content))))

    async def setup_turn(pool, sid, user_message, *args, **kwargs):
        await save(pool, sid, "user", user_message)
        return [{"role": "user", "content": user_message}], [], []

    async def tools(name, args, ctx):
        tag = args["t"]
        started.setdefault(tag, asyncio.Event()).set()
        if tag in gates:
            await gates[tag].wait()
        else:
            await asyncio.sleep(0.01)
        return ToolResult(content=f"result {tag}", status="success", error=None, duration_ms=1)

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(loop, "get_pool", lambda: FakePool())
    monkeypatch.setattr(loop, "_setup_turn", setup_turn)
    monkeypatch.setattr(loop, "_save_message", save)
    monkeypatch.setattr(loop, "_finalize_turn", noop)
    monkeypatch.setattr(loop, "get_client", lambda: ScriptedClient())
    monkeypatch.setattr(loop, "execute_tool", tools)
    monkeypatch.setattr(settings, "llm_cost_tracking", False)
    monkeypatch.setattr(settings, "confirmation_required", False)
    # A broken gate fails fast with ConversationBusy instead of hanging the suite.
    monkeypatch.setattr(writer, "USER_WAIT_S", 2.0)
    return rows, gates, started


def block(tag: str) -> list[tuple[str, object]]:
    """The rows one whole turn stores, in order."""
    return [
        ("user", tag),
        (
            "assistant",
            [{"type": "tool_use", "id": f"tu_{tag}", "name": "slow_tool", "input": {"t": tag}}],
        ),
        ("user", [{"type": "tool_result", "tool_use_id": f"tu_{tag}", "content": f"result {tag}"}]),
        ("assistant", [{"type": "text", "text": f"answer {tag}"}]),
    ]


async def stream(message: str, device: str | None = None) -> list[str]:
    return [c async for c in loop.run_turn_stream(str(SID), message, device=device)]


def started_task(coro) -> asyncio.Task:
    return asyncio.create_task(coro)


async def settled(awaitable):
    """Await with a bound, so a broken gate fails the test instead of hanging it."""
    return await asyncio.wait_for(awaitable, 5)


@pytest.mark.parametrize("streaming", [True, False])
async def test_two_turns_at_once_never_interleave(env, streaming):
    """Pins the lease itself: without hold() the two turns' rows interleave and a tool_use is
    split from its tool_result. Neither request names a device, so the second waits."""
    rows, _, _ = env
    if streaming:
        a, b = await asyncio.gather(stream("A"), stream("B"))
        assert not any(c.startswith("event: stopped") for c in a + b)
        assert any("answer A" in c for c in a) and any("answer B" in c for c in b)
    else:
        a, b = await asyncio.gather(loop.run_turn(str(SID), "A"), loop.run_turn(str(SID), "B"))
        assert (a[1], b[1]) == ("answer A", "answer B")

    assert rows in (block("A") + block("B"), block("B") + block("A"))
    assert api_errors(reloaded(rows)) == []


@pytest.mark.parametrize("streaming", [True, False])
async def test_a_newer_message_from_the_same_device_cancels_the_running_turn(env, streaming):
    """Pins Lease.replaced_by and the cancel in acquire(): without them B waits behind A's hung
    tool and gives up busy."""
    rows, gates, started = env
    gates["A"] = asyncio.Event()
    started["A"] = asyncio.Event()
    if streaming:
        first = started_task(stream("A", device="pixel"))
    else:
        first = started_task(loop.run_turn(str(SID), "A", device="pixel"))
    await started["A"].wait()

    second = await stream("B", device="pixel")

    old = await settled(first)
    if streaming:
        assert old[-2] == 'event: stopped\ndata: {"reason": "superseded"}\n\n'
        assert old[-1] == "event: done\ndata: {}\n\n"
    else:
        assert old == (str(SID), loop.STOPPED_TEXT["superseded"])
    assert any("answer B" in c for c in second)
    assert rows[:2] == block("A")[:2]
    assert rows[2][1][0]["tool_use_id"] == "tu_A" and rows[2][1][0]["is_error"] is True
    assert rows[3:] == block("B")
    assert api_errors(reloaded(rows)) == []


async def test_a_message_from_another_device_waits_then_runs_in_order(env):
    """Pins the wait: a different device never cancels, it queues behind the running turn."""
    rows, gates, started = env
    gates["A"] = asyncio.Event()
    started["A"] = asyncio.Event()
    first = started_task(stream("A", device="desk"))
    await started["A"].wait()

    seen: list[str] = []

    async def follow():
        async for chunk in loop.run_turn_stream(str(SID), "B", device="phone"):
            seen.append(chunk)

    second = started_task(follow())
    await asyncio.sleep(0.05)
    assert seen == [loop._WAITING_EVENT]
    assert ("user", "B") not in rows

    gates["A"].set()
    a = await settled(first)
    await settled(second)
    assert not any(c.startswith("event: stopped") for c in a + seen)
    assert rows == block("A") + block("B")


async def test_a_note_written_by_sazed_during_a_turn_lands_after_the_turn(env, monkeypatch):
    """Pins the lease in jobs.service._post_to_session: without it the note lands between the
    turn's tool_use and its result."""
    rows, gates, started = env
    gates["A"] = asyncio.Event()
    started["A"] = asyncio.Event()

    class NotePool:
        async def execute(self, sql, sid, content):
            rows.append(("assistant", json.loads(content)))

    monkeypatch.setattr(service, "get_pool", lambda: NotePool())
    job = {
        "id": "job1",
        "title": "look it up",
        "kind": "research",
        "status": "succeeded",
        "requested_by": f"session:{SID}",
        "meta": {},
    }

    turn = started_task(stream("A", device="desk"))
    await started["A"].wait()
    note = started_task(service._post_to_session(job))
    await asyncio.sleep(0.05)
    assert len(rows) == 2

    gates["A"].set()
    await settled(turn)
    await settled(note)
    assert rows[:4] == block("A")
    assert rows[4] == ("assistant", [{"type": "text", "text": service.session_note(job)}])


async def test_user_turns_go_before_a_waiting_note_even_when_they_arrive_later():
    """Pins _Conversation.next_up: Sazed's own writes wait behind every user turn."""
    order: list[str] = []
    holder = writer.Lease(SID, "desk", writer.USER)
    await writer.acquire(holder, 1)

    async def write(name: str, kind: str):
        async with writer.hold(writer.Lease(SID, name, kind), wait_s=1):
            order.append(name)

    note = started_task(write("note", writer.SAZED))
    await asyncio.sleep(0.01)
    user = started_task(write("phone", writer.USER))
    await asyncio.sleep(0.01)
    await writer.release(holder)
    await settled(asyncio.gather(note, user))
    assert order == ["phone", "note"]


async def test_a_hung_turn_loses_its_lease_and_the_next_writer_gets_in(monkeypatch):
    """Pins LEASE_MAX_S in _heartbeat: a heartbeat that renewed forever would keep a hung turn's
    lease alive and the waiter would give up busy."""
    monkeypatch.setattr(writer, "LEASE_TTL_S", 0.2)
    monkeypatch.setattr(writer, "HEARTBEAT_S", 0.05)
    monkeypatch.setattr(writer, "LEASE_MAX_S", 0.3)
    hung_lease = writer.Lease(SID, "desk", writer.USER)
    entered = asyncio.Event()

    async def hang():
        async with writer.hold(hung_lease):
            entered.set()
            await asyncio.Event().wait()

    hung = started_task(hang())
    await entered.wait()
    t0 = asyncio.get_running_loop().time()
    async with writer.hold(writer.Lease(SID, "phone", writer.USER), wait_s=3):
        waited = asyncio.get_running_loop().time() - t0
    assert waited >= 0.3
    assert hung_lease.stopped == "expired"
    with pytest.raises(asyncio.CancelledError):
        await settled(hung)


async def test_a_turn_that_died_without_releasing_does_not_block_the_next(lease_store):
    """Pins the finished-task check in acquire(): the dead holder's heartbeat would otherwise
    keep its row alive."""

    async def die():
        await writer.acquire(writer.Lease(SID, "desk", writer.USER), 1)

    await started_task(die())
    async with writer.hold(writer.Lease(SID, "phone", writer.USER), wait_s=0.5) as lease:
        assert lease_store.rows[SID]["holder"] == lease.token
    assert SID not in lease_store.rows


async def test_a_row_left_by_a_crashed_process_clears_when_it_expires(lease_store, monkeypatch):
    """Pins the expiry in the claim: a row whose holder never comes back frees itself."""
    monkeypatch.setattr(writer, "POLL_S", 0.02)
    now = asyncio.get_running_loop().time()
    lease_store.rows[SID] = {
        "holder": uuid.uuid4(),
        "device": None,
        "kind": "user",
        "expires_at": now + 0.2,
    }
    async with writer.hold(writer.Lease(SID, None, writer.USER), wait_s=2):
        waited = asyncio.get_running_loop().time() - now
    assert waited >= 0.2


async def test_a_waiter_past_its_limit_gives_up_busy(env):
    rows, gates, started = env
    gates["A"] = asyncio.Event()
    started["A"] = asyncio.Event()
    first = started_task(stream("A", device="desk"))
    await started["A"].wait()

    with pytest.raises(writer.ConversationBusy):
        async with writer.hold(writer.Lease(SID, "phone", writer.USER), wait_s=0.05):
            pass
    gates["A"].set()
    await settled(first)
    assert rows == block("A")


def hanging_holder(lease: writer.Lease, log: list[str], cleanup_s: float = 0.05):
    """A turn that hangs until cancelled, then writes one shielded cleanup row, as a cancelled
    loop turn writes its interrupted tool_result."""
    entered = asyncio.Event()

    async def cleanup():
        await asyncio.sleep(cleanup_s)
        log.append("old: interrupted tool_result")

    async def run():
        async with writer.hold(lease):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.shield(cleanup())
                log.append("old: cleanup finished")
                raise

    return started_task(run()), entered


async def test_the_heartbeat_stops_its_own_turn_at_the_cap(lease_store, monkeypatch):
    """Pins the _stop at LEASE_MAX_S in _heartbeat: with only a return there, the turn keeps
    writing after its row lapses, and another process could claim it beside the turn."""
    monkeypatch.setattr(writer, "LEASE_TTL_S", 0.2)
    monkeypatch.setattr(writer, "HEARTBEAT_S", 0.05)
    monkeypatch.setattr(writer, "LEASE_MAX_S", 0.15)
    lease = writer.Lease(SID, "desk", writer.USER)
    log: list[str] = []
    task, entered = hanging_holder(lease, log)
    await entered.wait()

    with pytest.raises(asyncio.CancelledError):
        await settled(task)
    assert lease.stopped == "expired"
    assert log == ["old: interrupted tool_result", "old: cleanup finished"]
    assert SID not in lease_store.rows


async def test_failing_renews_stop_the_turn_before_its_row_lapses(lease_store, monkeypatch):
    """Pins the deadline check after a failed renew: with a plain continue, the turn runs on
    after its row expires and another process can claim it."""
    monkeypatch.setattr(writer, "LEASE_TTL_S", 1.0)
    monkeypatch.setattr(writer, "HEARTBEAT_S", 0.25)

    async def broken_renew(lease):
        raise ConnectionError("database blip")

    monkeypatch.setattr(lease_store, "renew", broken_renew)
    lease = writer.Lease(SID, "desk", writer.USER)
    entered = asyncio.Event()
    stopped_at: list[float] = []

    async def run():
        async with writer.hold(lease):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stopped_at.append(asyncio.get_running_loop().time())
                raise

    task = started_task(run())
    await entered.wait()
    expires_at = lease_store.rows[SID]["expires_at"]

    with pytest.raises(asyncio.CancelledError):
        await settled(task)
    assert lease.stopped == "expired"
    assert stopped_at[0] < expires_at


async def test_a_takeover_waits_for_the_old_turns_cleanup(monkeypatch):
    """Pins the wait in _take_over_from: without it the new turn's first row lands before the
    expired turn's interrupted tool_result."""
    monkeypatch.setattr(writer, "LEASE_TTL_S", 0.1)
    # No beat before the deadline, so the waiter, not the heartbeat, finds the lease run out.
    monkeypatch.setattr(writer, "HEARTBEAT_S", 10.0)
    log: list[str] = []
    old = writer.Lease(SID, "desk", writer.USER)
    task, entered = hanging_holder(old, log)
    await entered.wait()

    async with writer.hold(writer.Lease(SID, "phone", writer.USER), wait_s=2):
        log.append("new: user message")
    assert old.stopped == "expired"
    assert log == ["old: interrupted tool_result", "old: cleanup finished", "new: user message"]
    with pytest.raises(asyncio.CancelledError):
        await settled(task)


async def test_a_takeover_stops_waiting_for_a_stuck_cleanup(monkeypatch):
    """Pins TAKEOVER_WAIT_S: a stopped turn whose cleanup outlasts the bound does not block
    the conversation past it."""
    monkeypatch.setattr(writer, "LEASE_TTL_S", 0.1)
    monkeypatch.setattr(writer, "HEARTBEAT_S", 10.0)
    monkeypatch.setattr(writer, "TAKEOVER_WAIT_S", 0.1)
    log: list[str] = []
    task, entered = hanging_holder(writer.Lease(SID, "desk", writer.USER), log, cleanup_s=1.0)
    await entered.wait()

    async with writer.hold(writer.Lease(SID, "phone", writer.USER), wait_s=2):
        log.append("new: user message")
    assert log == ["new: user message"]
    with pytest.raises(asyncio.CancelledError):
        await settled(task)


async def test_a_waiter_cancelled_mid_claim_releases_the_row(lease_store, monkeypatch):
    """Pins the release in acquire()'s except path: a claim that committed before its waiter
    was cancelled would hold the row for a whole TTL."""
    monkeypatch.setattr(writer, "LEASE_TTL_S", 2.0)
    monkeypatch.setattr(writer, "POLL_S", 0.02)
    real_claim = lease_store.claim
    in_flight = asyncio.Event()

    async def slow_reply_claim(lease):
        won = await real_claim(lease)
        in_flight.set()
        await asyncio.sleep(0.05)
        return won

    monkeypatch.setattr(lease_store, "claim", slow_reply_claim)
    cut_off = started_task(writer.acquire(writer.Lease(SID, "desk", writer.USER), 1))
    await in_flight.wait()
    cut_off.cancel()
    with pytest.raises(asyncio.CancelledError):
        await settled(cut_off)

    monkeypatch.setattr(lease_store, "claim", real_claim)
    t0 = asyncio.get_running_loop().time()
    async with writer.hold(writer.Lease(SID, "phone", writer.USER), wait_s=2):
        waited = asyncio.get_running_loop().time() - t0
    assert waited < 1.0


async def test_stopping_a_stopping_turn_again_lets_its_cleanup_finish():
    """Pins the once-only _stop: a third same-device message would cancel the first turn's
    shielded cleanup a second time, and the third turn could write before that row lands."""
    log: list[str] = []
    task, entered = hanging_holder(writer.Lease(SID, "pixel", writer.USER), log)
    await entered.wait()

    async def write(name: str):
        async with writer.hold(writer.Lease(SID, "pixel", writer.USER), wait_s=2):
            log.append(name)

    second = started_task(write("B"))
    await asyncio.sleep(0.01)
    third = started_task(write("C"))
    await settled(asyncio.gather(second, third, return_exceptions=True))
    with pytest.raises(asyncio.CancelledError):
        await settled(task)
    assert log == ["old: interrupted tool_result", "old: cleanup finished", "C"]


async def test_a_cancelled_turn_lets_go_only_after_its_last_row_lands(env, monkeypatch):
    """Pins loop._write_through_cancel: with a bare shield the cancelled turn releases its lease
    while its tool_result row is still being written, and the next turn's row lands first."""
    rows, _, _ = env
    save = loop._save_message
    writing = asyncio.Event()

    async def slow_result_save(pool, sid, role, content):
        if role == "user" and not isinstance(content, str) and not writing.is_set():
            writing.set()
            await asyncio.sleep(0.05)
        await save(pool, sid, role, content)

    monkeypatch.setattr(loop, "_save_message", slow_result_save)
    first = started_task(stream("A", device="pixel"))
    await writing.wait()

    second = await stream("B", device="pixel")

    await settled(first)
    assert any("answer B" in c for c in second)
    assert rows == block("A")[:3] + block("B")


async def test_two_cancels_still_let_the_cleanup_row_land_first():
    """Pins the loop in loop._write_through_cancel: with a single wait, a second cancel (a
    stream abort, then a same-device stop) unwinds the turn and releases its lease before its
    row lands."""
    log: list[str] = []

    async def write():
        await asyncio.sleep(0.05)
        log.append("row")

    async def turn():
        try:
            await loop._write_through_cancel(write())
        finally:
            log.append("turn unwinds")

    task = started_task(turn())
    await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await settled(task)
    assert log == ["row", "turn unwinds"]
