"""Card 08add740: a batch of tool calls is decided on one reading of the policy settings."""

import uuid
from collections import Counter
from unittest.mock import AsyncMock

import pytest

from app.agent import loop, think_loop, tools
from app.config import settings
from tests.test_change_record import _END, _block, _http, _reply
from tests.test_conversational_cards import FakePool

SID = uuid.UUID("dddddddd-dddd-dddd-dddd-dddddddddddd")
TASK = _block("create_task", {"list_id": "l-1", "title": "a"}, "tu_task")
FILE = _block("create_file", {"name": "n.md", "content": "x"}, "tu_file")


@pytest.fixture
def strict_after_first_call(monkeypatch):
    """The gateway answers 200, and the first call it gets turns autonomy_line_strict on."""
    monkeypatch.setattr(settings, "autonomy_line_strict", False)
    seen: list[str] = []

    async def send(client, method, url, **kwargs):
        seen.append(url)
        if len(seen) == 1:
            monkeypatch.setattr(settings, "autonomy_line_strict", True)
        return _http(200, {"id": "x"})

    gateway = AsyncMock(side_effect=send)
    monkeypatch.setattr(tools, "_send_gateway_request", gateway)
    monkeypatch.setattr(tools, "get_client", lambda: AsyncMock())
    tools.clear_tool_cache()
    yield gateway
    tools.clear_tool_cache()


@pytest.fixture(params=["batch", "streaming"])
def chat_batch(request):
    """Run blocks as the chat loop does: one batch context, the pre-check, then the executor."""

    async def run(blocks):
        ctx = await loop._batch_context(SID, "chat", True, "run-1")
        regular = [b for b in blocks if not loop._asks_in_chat(b, ctx)]
        args = (FakePool(), SID, regular, Counter(), 0, ctx)
        if request.param == "batch":
            results, _ = await loop._execute_regular_tools(*args)
            return [result for _, result in results], regular
        done = [r async for _, r, _ in loop._execute_regular_tools_streaming(*args)]
        return done, regular

    return run


async def test_a_chat_batch_keeps_its_decisions_when_a_setting_changes_midway(
    strict_after_first_call, chat_batch, recorded_rows
):
    """The first call turns strict on; the second, a reversible write, still runs as decided."""
    results, regular = await chat_batch([TASK, FILE])

    assert regular == [TASK, FILE]
    assert sorted(r.status for r in results) == ["success", "success"]
    assert strict_after_first_call.await_count == 2
    assert settings.autonomy_line_strict is True
    assert sorted((r["tool"], r["status"]) for r in recorded_rows) == [
        ("create_file", "done"),
        ("create_task", "done"),
    ]

    next_ctx = await loop._batch_context(SID, "chat", True, "run-2")
    assert loop._asks_in_chat(FILE, next_ctx) is True


async def test_a_think_batch_keeps_its_decisions_when_a_setting_changes_midway(
    strict_after_first_call, monkeypatch, memory_record
):
    """Think runs both calls of one reply on the reading taken when the batch began."""

    class Client:
        def __init__(self, responses):
            self.responses = list(responses)
            self.messages = self

        async def create(self, **kwargs):
            return self.responses.pop(0)

    async def noop(*args, **kwargs):
        return None

    async def no_memory():
        return []

    client = Client([_reply("tool_use", TASK, FILE), _END])
    monkeypatch.setattr(think_loop, "get_pool", lambda: FakePool())
    monkeypatch.setattr(think_loop, "load_memory", no_memory)
    monkeypatch.setattr(think_loop, "_save_message", noop)
    monkeypatch.setattr(think_loop, "get_client", lambda: client)
    monkeypatch.setattr(settings, "llm_cost_tracking", False)

    await think_loop.run_think(None, "morning", None, None)

    assert strict_after_first_call.await_count == 2
    assert settings.autonomy_line_strict is True
    assert memory_record.approvals == {}
    assert sorted((r["tool"], r["status"]) for r in memory_record.rows) == [
        ("create_file", "done"),
        ("create_task", "done"),
    ]
