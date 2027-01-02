"""Every chat and voice call declares the same tool list, built once from the registry."""

import json
import uuid
from types import SimpleNamespace

import pytest

from app.agent import loop, tools
from app.config import settings
from tests.conftest import sensitive_names
from tests.test_conversational_cards import FakeClient, _response

SID_A = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
SID_B = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
FILER_ONLY_TOOLS = {
    "vault_file_note",
    "vault_unfile_note",
    "vault_put_on_list",
    "vault_take_off_list",
    "vault_start_list",
    "vault_take_back_list",
}


class RecordingPool:
    def __init__(self):
        self.sql: list[str] = []

    async def fetch(self, sql, *args):
        self.sql.append(sql)
        return []

    async def fetchrow(self, sql, *args):
        self.sql.append(sql)
        return None

    async def execute(self, sql, *args):
        self.sql.append(sql)
        return "OK"


@pytest.fixture
def turn_env(monkeypatch):
    """The real _setup_turn and loops, with storage, prompt and model stubbed."""
    pool = RecordingPool()

    async def noop(*args, **kwargs):
        return None

    async def system_prompt(mode="chat", user_message="", carry=None):
        return [{"type": "text", "text": "SYSTEM"}]

    monkeypatch.setattr(loop, "get_pool", lambda: pool)
    monkeypatch.setattr(loop, "_save_message", noop)
    monkeypatch.setattr(loop, "_finalize_turn", noop)
    monkeypatch.setattr(loop, "_generate_session_title", noop)
    monkeypatch.setattr(loop, "_build_system_prompt", system_prompt)
    monkeypatch.setattr(settings, "llm_cost_tracking", False)
    monkeypatch.setattr(settings, "confirmation_required", False)
    return pool


def install(monkeypatch, responses) -> FakeClient:
    client = FakeClient(responses)

    async def create(**kwargs):
        client.calls.append(kwargs)
        return client.responses.pop(0)

    client.create = create
    monkeypatch.setattr(loop, "get_client", lambda: client)
    return client


def old_request_tools_call(tid: str = "tu1") -> SimpleNamespace:
    return SimpleNamespace(
        type="tool_use", id=tid, name="request_tools", input={"categories": ["github"]}
    )


async def run(streaming: bool, mode: str = "chat", message: str = "hi", sid=SID_A):
    if streaming:
        return [c async for c in loop.run_turn_stream(str(sid), message, mode=mode)]
    return await loop.run_turn(str(sid), message, mode=mode)


async def test_setup_turn_gives_byte_identical_tools_for_any_message_mode_and_session(turn_env):
    serialized = set()
    for sid in (SID_A, SID_B):
        for mode in ("chat", "voice"):
            for message in ("what's on my board", "restart jellyfin", "hello"):
                _, _, chat_tools = await loop._setup_turn(turn_env, sid, message, mode, "UTC", None)
                assert chat_tools is tools.CHAT_TOOLS
                serialized.add(json.dumps(chat_tools))
    assert len(serialized) == 1
    assert not [sql for sql in turn_env.sql if "selected_tools" in sql]


def test_only_the_last_tool_carries_the_cache_mark():
    marked = [i for i, t in enumerate(tools.CHAT_TOOLS) if "cache_control" in t]
    assert marked == [len(tools.CHAT_TOOLS) - 1]
    assert tools.CHAT_TOOLS[-1]["cache_control"] == loop.CACHE_1H


def test_every_registered_tool_but_the_filer_and_undo_only_set_is_declared_in_registry_order():
    """Chat declares TOOLS minus the tools only the notes filer or an undo may call."""
    assert [t["name"] for t in tools.CHAT_TOOLS] == [
        t.name for t in tools.TOOLS if t.name not in FILER_ONLY_TOOLS
    ]
    assert FILER_ONLY_TOOLS <= set(tools._tool_index)
    assert "request_tools" not in tools._tool_index


def test_devices_is_one_argument_free_internal_read_in_its_own_category():
    declared = next(t for t in tools.CHAT_TOOLS if t["name"] == "devices")
    assert declared["input_schema"] == {"type": "object", "properties": {}}
    assert tools._tool_index["devices"].method == "INTERNAL"
    assert tools.TOOL_CATEGORIES["devices"] == ["devices", "send_to_device"]
    assert "- devices: " in tools.reach_paragraph()
    assert tools.is_untrusted("devices")
    assert "devices" not in sensitive_names()


def test_send_to_device_is_one_fixed_internal_tool_wrapped_and_not_gated():
    names = [t["name"] for t in tools.CHAT_TOOLS]
    assert names.count("send_to_device") == 1
    declared = next(t for t in tools.CHAT_TOOLS if t["name"] == "send_to_device")
    assert set(declared["input_schema"]["properties"]) == {"kind", "device", "url", "text", "title"}
    assert declared["input_schema"]["required"] == ["kind"]
    assert "Open button" in declared["description"]
    assert "never opened unasked" in declared["description"]
    assert tools._tool_index["send_to_device"].method == "INTERNAL"
    assert tools.is_untrusted("send_to_device")
    assert "send_to_device" not in sensitive_names()


@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.parametrize("mode", ["chat", "voice"])
async def test_no_tool_is_added_or_removed_during_a_turn(turn_env, monkeypatch, streaming, mode):
    before = json.dumps(tools.CHAT_TOOLS)
    client = install(
        monkeypatch,
        [
            _response("tool_use", old_request_tools_call("tu1")),
            _response("tool_use", old_request_tools_call("tu2")),
            _response("end_turn", SimpleNamespace(type="text", text="Done.")),
        ],
    )
    await run(streaming, mode)
    assert len(client.calls) == 3
    for call in client.calls:
        assert call["tools"] is tools.CHAT_TOOLS
    assert json.dumps(tools.CHAT_TOOLS) == before
    assert not [sql for sql in turn_env.sql if "selected_tools" in sql]


@pytest.mark.parametrize("streaming", [True, False])
async def test_an_unregistered_tool_gets_an_error_result(turn_env, monkeypatch, streaming):
    client = install(
        monkeypatch,
        [
            _response("tool_use", old_request_tools_call()),
            _response("end_turn", SimpleNamespace(type="text", text="Done.")),
        ],
    )
    await run(streaming)
    results = client.calls[1]["messages"][-1]["content"]
    assert results[0]["tool_use_id"] == "tu1"
    assert results[0]["is_error"] is True
    assert "Unknown tool: request_tools" in results[0]["content"]


@pytest.mark.parametrize("streaming", [True, False])
async def test_synthesis_keeps_the_tools_and_forbids_calling_them(turn_env, monkeypatch, streaming):
    monkeypatch.setattr(settings, "agent_max_turns", 1)
    client = install(
        monkeypatch,
        [
            _response("tool_use", old_request_tools_call()),
            _response("end_turn", SimpleNamespace(type="text", text="Done.")),
        ],
    )
    await run(streaming)
    loop_call, synth_call = client.calls
    assert "tool_choice" not in loop_call
    assert synth_call["tools"] is tools.CHAT_TOOLS
    assert synth_call["tool_choice"] == {"type": "none"}
    assert synth_call["system"] == loop_call["system"]
