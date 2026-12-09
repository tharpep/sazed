"""A cut-off turn never leaves a conversation the Messages API rejects."""

import asyncio
import json
import logging
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import anyio
import pytest

from app.agent import loop, think_loop
from app.agent.history import INTERRUPTED, merge_same_role, repair_history
from app.agent.tools import ToolResult
from app.config import settings
from tests.test_conversational_cards import FakeClient, FakePool, _response

SID = uuid.UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")


def api_errors(messages: list[dict]) -> list[str]:
    """The tool pairing and role rules of the Messages API, checked independently of the repair."""
    errors = []
    for i, m in enumerate(messages):
        content = m["content"]
        if not (content.strip() if isinstance(content, str) else content):
            errors.append(f"{i}: empty {m['role']} message")
        if i and messages[i - 1]["role"] == m["role"]:
            errors.append(f"{i}: two {m['role']} messages in a row")
        blocks = [] if isinstance(content, str) else content
        prev = messages[i - 1] if i else None
        prev_ids = (
            [b["id"] for b in prev["content"] if b.get("type") == "tool_use"]
            if prev and prev["role"] == "assistant" and not isinstance(prev["content"], str)
            else []
        )
        if m["role"] == "user":
            result_ids = [b["tool_use_id"] for b in blocks if b.get("type") == "tool_result"]
            if result_ids != [b.get("tool_use_id") for b in blocks[: len(result_ids)]]:
                errors.append(f"{i}: text before a tool_result")
            if sorted(result_ids) != sorted(prev_ids):
                errors.append(f"{i}: results {result_ids} do not answer tool_use {prev_ids}")
    if messages and messages[0]["role"] != "user":
        errors.append("0: history does not start on a user message")
    last = messages[-1] if messages else None
    if last and last["role"] == "assistant" and not isinstance(last["content"], str):
        if any(b.get("type") == "tool_use" for b in last["content"]):
            errors.append("last: tool_use with no result")
    return errors


def tool_use(tid: str, name: str = "slow_tool", args: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", id=tid, name=name, input=args or {})


def use(*ids: str) -> dict:
    return {
        "role": "assistant",
        "content": [{"type": "tool_use", "id": t, "name": "x", "input": {}} for t in ids],
    }


def result(tid: str, content: str = "r") -> dict:
    return {"type": "tool_result", "tool_use_id": tid, "content": content}


def ok(content: str = "ok") -> ToolResult:
    return ToolResult(content=content, status="success", error=None, duration_ms=1)


@pytest.fixture
def stored(monkeypatch):
    """Run turns against an in-memory message table; returns the rows as stored."""
    rows: list[tuple[str, object]] = [("user", "hi")]

    async def save(pool, sid, role, content):
        # A real insert waits on the database; a write cancelled here never lands.
        await asyncio.sleep(0.001)
        rows.append((role, json.loads(json.dumps(content))))

    async def setup_turn(*args, **kwargs):
        return [{"role": "user", "content": "hi"}], [], []

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(loop, "get_pool", lambda: FakePool())
    monkeypatch.setattr(loop, "_setup_turn", setup_turn)
    monkeypatch.setattr(loop, "_save_message", save)
    monkeypatch.setattr(loop, "_finalize_turn", noop)
    monkeypatch.setattr(settings, "llm_cost_tracking", False)
    monkeypatch.setattr(settings, "confirmation_required", False)
    return rows


def reloaded(rows) -> list[dict]:
    """The history the next turn sends, before any repair: stored rows plus the next message."""
    history = [{"role": r, "content": c} for r, c in rows] + [{"role": "user", "content": "next"}]
    return merge_same_role(history)


def install(monkeypatch, responses, tools):
    client = FakeClient(responses)

    async def create(**kwargs):
        client.calls.append(kwargs)
        return client.responses.pop(0)

    client.create = create
    monkeypatch.setattr(loop, "get_client", lambda: client)
    monkeypatch.setattr(loop, "execute_tool", tools)
    return client


def parallel_tools(fast_done: asyncio.Event):
    async def run(name, args, ctx):
        if name == "fast_tool":
            fast_done.set()
            return ok("fast result")
        await asyncio.Event().wait()

    return run


async def _consume_stream(fast_seen: asyncio.Event):
    async for chunk in loop.run_turn_stream(str(SID), "hi"):
        if chunk.startswith("event: tool_done"):
            fast_seen.set()


async def test_cancelled_stream_turn_keeps_finished_results_and_closes_the_rest(
    stored, monkeypatch
):
    """Reproduction: a client gone mid-tool used to leave a tool_use with no tool_result stored."""
    fast_done = asyncio.Event()
    install(
        monkeypatch,
        [_response("tool_use", tool_use("tu_fast", "fast_tool"), tool_use("tu_slow"))],
        parallel_tools(fast_done),
    )
    fast_seen = asyncio.Event()
    task = asyncio.create_task(_consume_stream(fast_seen))
    await fast_seen.wait()
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert api_errors(reloaded(stored)) == []
    role, results = stored[-1]
    assert role == "user"
    assert results[0] == {"type": "tool_result", "tool_use_id": "tu_fast", "content": "fast result"}
    assert results[1]["tool_use_id"] == "tu_slow"
    assert results[1]["content"] == INTERRUPTED and results[1]["is_error"] is True


async def test_cancelled_run_turn_stores_an_interrupted_result(stored, monkeypatch):
    running = asyncio.Event()

    async def hang(name, args, ctx):
        running.set()
        await asyncio.Event().wait()

    install(monkeypatch, [_response("tool_use", tool_use("tu1"))], hang)
    task = asyncio.create_task(loop.run_turn(str(SID), "hi"))
    await running.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert api_errors(reloaded(stored)) == []
    assert stored[-1][1][0]["content"] == INTERRUPTED


async def test_a_server_cancel_still_writes_the_cleanup_row(stored, monkeypatch):
    """Starlette cancels a disconnected stream through an anyio scope, which cancels again at
    every await; without the shield the cleanup write is cancelled and no result row lands."""
    fast_done = asyncio.Event()
    install(
        monkeypatch,
        [_response("tool_use", tool_use("tu_fast", "fast_tool"), tool_use("tu_slow"))],
        parallel_tools(fast_done),
    )
    fast_seen = asyncio.Event()
    async with anyio.create_task_group() as tg:
        tg.start_soon(_consume_stream, fast_seen)
        await fast_seen.wait()
        await asyncio.sleep(0.01)
        tg.cancel_scope.cancel()
    await asyncio.sleep(0.05)

    assert api_errors(reloaded(stored)) == []
    assert [r["tool_use_id"] for r in stored[-1][1]] == ["tu_fast", "tu_slow"]


async def test_a_stream_closed_at_tool_done_stores_the_real_result(stored, monkeypatch):
    async def fine(name, args, ctx):
        return ok("created")

    install(monkeypatch, [_response("tool_use", tool_use("tu1", "fast_tool"))], fine)
    stream = loop.run_turn_stream(str(SID), "hi")
    async for chunk in stream:
        if chunk.startswith("event: tool_done"):
            break
    await stream.aclose()

    assert stored[-1] == ("user", [result("tu1", "created")])


@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.parametrize("lands_first", [True, False])
async def test_a_cancel_while_the_results_commit_stores_them_once(
    stored, monkeypatch, streaming, lands_first
):
    writing = asyncio.Event()

    async def save(pool, sid, role, content):
        row = (role, json.loads(json.dumps(content)))
        if role == "user":
            if lands_first:
                stored.append(row)
            writing.set()
            await asyncio.sleep(0.05)
            if lands_first:
                return
        stored.append(row)

    async def fine(name, args, ctx):
        return ok()

    monkeypatch.setattr(loop, "_save_message", save)
    install(monkeypatch, [_response("tool_use", tool_use("tu1", "fast_tool"))], fine)
    if streaming:
        task = asyncio.create_task(_consume_stream(asyncio.Event()))
    else:
        task = asyncio.create_task(loop.run_turn(str(SID), "hi"))
    await writing.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.1)

    assert [role for role, _ in stored] == ["user", "assistant", "user"]


def test_an_identical_second_result_row_is_dropped_quietly(caplog):
    caplog.set_level(logging.INFO, logger="app.agent.history")
    out = repaired([
        {"role": "user", "content": "q"},
        use("tu1"),
        {"role": "user", "content": [result("tu1"), result("tu1"), {"type": "text", "text": "n"}]},
    ])
    assert out[2]["content"] == [result("tu1"), {"type": "text", "text": "n"}]
    assert [r.levelname for r in caplog.records] == ["INFO"]
    assert "second copy" in caplog.text


async def test_a_tool_that_raises_mid_stream_still_leaves_a_valid_history(stored, monkeypatch):
    async def boom(name, args, ctx):
        raise RuntimeError("gateway fell over")

    install(monkeypatch, [_response("tool_use", tool_use("tu1"))], boom)
    events = [chunk async for chunk in loop.run_turn_stream(str(SID), "hi")]

    assert events[-1].startswith("event: error")
    assert api_errors(reloaded(stored)) == []


@pytest.mark.parametrize("streaming", [True, False])
async def test_stuck_loop_answers_its_tool_calls_before_saying_it_is_stuck(
    stored, monkeypatch, streaming
):
    async def same(name, args, ctx):
        return ok()

    responses = [_response("tool_use", tool_use(f"tu{i}", "fast_tool", {"q": 1})) for i in range(3)]
    install(monkeypatch, responses, same)
    if streaming:
        [chunk async for chunk in loop.run_turn_stream(str(SID), "hi")]
    else:
        await loop.run_turn(str(SID), "hi")

    assert api_errors(reloaded(stored)) == []
    assert "stuck" in stored[-1][1][0]["text"]


@pytest.mark.parametrize("streaming", [True, False])
async def test_a_healthy_tool_turn_stores_what_it_always_stored(stored, monkeypatch, streaming):
    async def fine(name, args, ctx):
        return ok()

    install(
        monkeypatch,
        [
            _response("tool_use", tool_use("tu1", "fast_tool")),
            _response("end_turn", SimpleNamespace(type="text", text="Done.")),
        ],
        fine,
    )
    if streaming:
        [chunk async for chunk in loop.run_turn_stream(str(SID), "hi")]
    else:
        await loop.run_turn(str(SID), "hi")

    assert stored == [
        ("user", "hi"),
        ("assistant", [{"type": "tool_use", "id": "tu1", "name": "fast_tool", "input": {}}]),
        ("user", [{"type": "tool_result", "tool_use_id": "tu1", "content": "ok"}]),
        ("assistant", [{"type": "text", "text": "Done."}]),
    ]
    history = reloaded(stored)
    assert repair_history(history, SID) is history


# Repair on load, shape by shape.


def repaired(messages):
    out = repair_history(messages, SID)
    assert api_errors(out) == [], api_errors(out)
    return out


def test_orphan_tool_use_gets_an_interrupted_result_ahead_of_the_next_text(caplog):
    caplog.set_level(logging.WARNING, logger="app.agent.history")
    out = repaired(
        [{"role": "user", "content": "q"}, use("tu1"), {"role": "user", "content": "next"}]
    )
    assert out[2]["content"][0]["content"] == INTERRUPTED
    assert out[2]["content"][1] == {"type": "text", "text": "next"}
    assert str(SID) in caplog.text and "tu1" in caplog.text


def test_orphan_tool_result_is_dropped():
    out = repaired([
        {"role": "user", "content": [result("gone"), {"type": "text", "text": "q"}]},
        {"role": "assistant", "content": "a"},
    ])
    assert out[0]["content"] == [{"type": "text", "text": "q"}]


def test_a_user_message_of_only_orphan_results_goes_and_its_neighbours_join():
    out = repaired([
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "a"},
        {"role": "user", "content": [result("gone")]},
        {"role": "assistant", "content": "b"},
        {"role": "user", "content": "next"},
    ])
    assert [m["role"] for m in out] == ["user", "assistant", "user"]


@pytest.mark.parametrize("role", ["user", "assistant"])
def test_two_messages_of_one_role_in_a_row_are_merged(role):
    other = "assistant" if role == "user" else "user"
    first = {"role": other, "content": "x"} if role == "assistant" else None
    messages = [m for m in [first] if m] + [
        {"role": role, "content": "one"},
        {"role": role, "content": "two"},
    ]
    if role == "assistant":
        messages.append({"role": "user", "content": "next"})
    out = repaired(messages)
    merged = out[1] if role == "assistant" else out[0]
    assert merged["content"] == [{"type": "text", "text": "one"}, {"type": "text", "text": "two"}]


@pytest.mark.parametrize("empty", ["", "  ", []])
def test_empty_assistant_message_is_dropped(empty):
    out = repaired([
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": empty},
        {"role": "user", "content": "again"},
    ])
    assert len(out) == 1


def test_cancelled_parallel_call_keeps_the_results_present():
    out = repaired([
        {"role": "user", "content": "q"},
        use("tu1", "tu2", "tu3"),
        {"role": "user", "content": [result("tu2", "two")]},
        {"role": "user", "content": "next"},
    ])
    blocks = out[2]["content"]
    assert blocks[0] == result("tu2", "two")
    assert [b["tool_use_id"] for b in blocks[1:3]] == ["tu1", "tu3"]
    assert all(b["content"] == INTERRUPTED for b in blocks[1:3])
    assert blocks[3] == {"type": "text", "text": "next"}


def test_text_ahead_of_a_result_moves_behind_it():
    out = repaired([
        {"role": "user", "content": "q"},
        use("tu1"),
        {"role": "user", "content": [{"type": "text", "text": "t"}, result("tu1")]},
    ])
    assert out[2]["content"] == [result("tu1"), {"type": "text", "text": "t"}]


def test_a_second_result_for_one_call_is_dropped():
    out = repaired([
        {"role": "user", "content": "q"},
        use("tu1"),
        {"role": "user", "content": [result("tu1", "a"), result("tu1", "b")]},
    ])
    assert out[2]["content"] == [result("tu1", "a")]


def test_a_trailing_tool_use_gets_a_result_message():
    out = repaired([{"role": "user", "content": "q"}, use("tu1")])
    assert out[-1]["content"][0]["tool_use_id"] == "tu1"


VALID = [
    [{"role": "user", "content": "q"}],
    [
        {"role": "user", "content": "[Context from earlier in our conversation]\nS"},
        {"role": "assistant", "content": "Understood."},
        {"role": "user", "content": "q"},
        use("a", "b"),
        {"role": "user", "content": [result("b"), {**result("a"), "is_error": True}]},
        {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
        {"role": "user", "content": "next"},
    ],
    [
        {"role": "user", "content": "q"},
        use("a"),
        {"role": "user", "content": [result("a"), {"type": "text", "text": "and this"}]},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "", "signature": "s"}]},
        {"role": "user", "content": "next"},
    ],
]


@pytest.mark.parametrize("history", VALID)
def test_repair_is_a_no_op_on_a_valid_history(history, caplog):
    caplog.set_level(logging.WARNING, logger="app.agent.history")
    before = json.dumps(history)
    assert repair_history(history, SID) is history
    assert json.dumps(history) == before
    assert caplog.text == ""


async def test_setup_turn_repairs_a_stored_orphan_before_the_first_call(monkeypatch):
    class Rows(FakePool):
        async def fetch(self, sql, *args):
            return [
                {"role": "user", "content": json.dumps("q")},
                {"role": "assistant", "content": json.dumps(use("tu1")["content"])},
            ]

    async def passthrough(pool, sid, messages):
        return messages

    async def system_prompt(mode="chat", user_message="", carry=None):
        return []

    monkeypatch.setattr(loop, "_save_message", AsyncMock())
    monkeypatch.setattr(loop, "_apply_context_window", passthrough)
    monkeypatch.setattr(loop, "_build_system_prompt", system_prompt)
    messages, _, _ = await loop._setup_turn(Rows(), SID, "next", "chat", "UTC", None)
    assert api_errors(messages) == []
    assert messages[-1]["content"][0]["content"] == INTERRUPTED


async def test_think_loop_repairs_its_history_before_calling_the_model(monkeypatch):
    class Rows(FakePool):
        async def fetch(self, sql, *args):
            return [
                {"role": "user", "content": json.dumps("prompt")},
                {"role": "assistant", "content": json.dumps(use("tu1")["content"])},
            ]

        async def fetchrow(self, sql, *args):
            return None

    client = FakeClient([])

    async def create(**kwargs):
        client.calls.append(json.loads(json.dumps(kwargs["messages"])))
        return _response("end_turn", SimpleNamespace(type="text", text="Nothing."))

    client.create = create
    monkeypatch.setattr(think_loop, "get_pool", lambda: Rows())
    monkeypatch.setattr(think_loop, "get_client", lambda: client)
    monkeypatch.setattr(think_loop, "load_memory", AsyncMock(return_value=[]))
    monkeypatch.setattr(think_loop, "get_think_tool_schemas", lambda: [])
    monkeypatch.setattr(settings, "llm_cost_tracking", False)
    await think_loop.run_think(str(SID), None, None, "UTC")
    assert api_errors(client.calls[0]) == []


class ThinkTable:
    """The think session's tables in memory: message rows and the action_logs inserts that ran."""

    def __init__(self):
        self.rows: list[tuple[str, object]] = []
        self.action_logs: list[tuple[str, str]] = []

    async def fetch(self, sql, *args):
        return [{"role": r, "content": json.dumps(c)} for r, c in self.rows]

    async def fetchrow(self, sql, *args):
        return None

    async def execute(self, sql, *args):
        await asyncio.sleep(0)
        if sql.lstrip().startswith("INSERT INTO messages"):
            self.rows.append((args[1], json.loads(args[2])))
        if sql.lstrip().startswith("INSERT INTO action_logs"):
            self.action_logs.append((json.loads(args[2])["title"], args[3]))
        return "OK"


async def _stuck_think_run(monkeypatch) -> ThinkTable:
    table = ThinkTable()

    async def titled(name, args, ctx):
        return ok(f"made {args['title']}")

    def call(tid, title):
        return tool_use(tid, "create_task", {"title": title})

    client = FakeClient(
        [
            _response("tool_use", call("tu1", "a")),
            _response("tool_use", call("tu2", "a")),
            _response("tool_use", call("tu3a", "b"), call("tu3b", "a")),
        ]
    )

    async def create(**kwargs):
        return client.responses.pop(0)

    client.create = create
    monkeypatch.setattr(think_loop, "get_pool", lambda: table)
    monkeypatch.setattr(think_loop, "get_client", lambda: client)
    monkeypatch.setattr(think_loop, "load_memory", AsyncMock(return_value=[]))
    monkeypatch.setattr(think_loop, "get_think_tool_schemas", lambda: [])
    monkeypatch.setattr(think_loop, "execute_tool", titled)
    monkeypatch.setattr(settings, "llm_cost_tracking", False)
    await think_loop.run_think(str(SID), None, None, "UTC")
    return table


async def test_think_stuck_loop_answers_its_tool_calls(monkeypatch):
    table = await _stuck_think_run(monkeypatch)

    assert api_errors(reloaded(table.rows)) == []


async def test_think_stuck_loop_stores_the_real_result_of_a_call_that_ran(monkeypatch):
    table = await _stuck_think_run(monkeypatch)

    answered = {
        b["tool_use_id"]: b["content"]
        for role, content in table.rows
        if role == "user" and not isinstance(content, str)
        for b in content
    }
    assert answered["tu3a"] == "made b"


async def test_think_stuck_loop_writes_the_action_logs_of_its_last_batch(monkeypatch):
    table = await _stuck_think_run(monkeypatch)

    assert ("b", "made b") in table.action_logs


# The context window never cuts between a tool_use and its result.


def _mixed_history(turns: int) -> list[dict]:
    out = []
    for i in range(turns):
        out.append({"role": "user", "content": f"q{i}"})
        if i % 3 == 0:
            out.append(use(f"a{i}", f"b{i}"))
            out.append({"role": "user", "content": [result(f"a{i}"), result(f"b{i}")]})
        if i % 3 == 1:
            out += [use(f"c{i}"), {"role": "user", "content": [result(f"c{i}")]}, use(f"d{i}")]
            out.append({"role": "user", "content": [result(f"d{i}")]})
        out.append({"role": "assistant", "content": [{"type": "text", "text": f"a{i}"}]})
    return out


@pytest.mark.parametrize("window", range(2, 12))
async def test_trim_at_every_window_size_keeps_tool_pairs_whole(monkeypatch, window):
    monkeypatch.setattr(settings, "session_window_size", window)
    history = _mixed_history(12)
    pool = AsyncMock()
    pool.fetchrow.return_value = {"context_summary": None, "summarized_through": 0}
    with patch.object(loop, "compress_context", AsyncMock(return_value="S")):
        out = await loop._apply_context_window(pool, SID, history)
    sent = out + [{"role": "user", "content": "next"}]
    assert api_errors(sent) == []
    assert repair_history(sent, SID) is sent


@pytest.mark.parametrize("stored_cut", range(0, 30))
async def test_a_stored_cut_on_a_tool_result_moves_to_a_clean_start(stored_cut):
    history = _mixed_history(12)
    pool = AsyncMock()
    pool.fetchrow.return_value = {"context_summary": "S", "summarized_through": stored_cut}
    with patch.object(loop, "compress_context", AsyncMock(return_value="S2")):
        out = await loop._apply_context_window(pool, SID, history)
    sent = out + [{"role": "user", "content": "next"}]
    assert api_errors(sent) == []
