"""Card c7630bb7: the choke point refuses a tool outside the calling actor's tool set."""

import uuid
from unittest.mock import AsyncMock

import httpx
import pytest

from app.agent import tools
from app.agent.context import ToolContext
from app.policy import Decision, decide
from tests.test_policy import tool_call

SID = uuid.UUID("dddddddd-dddd-dddd-dddd-dddddddddddd")
THINK = ToolContext("think", str(SID), "run-1", False)
CHAT = ToolContext("chat", str(SID), None, True)
AUTOMATION = ToolContext("automation", str(SID), None, False)

EVENT = {"summary": "Lunch", "start": "2026-12-09T12:00:00Z"}
TASK = {"list_id": "l-1", "title": "a"}
EMAIL = {"to": "a@example.com", "subject": "hi", "body": "hi"}


@pytest.fixture
def gateway(monkeypatch):
    request = httpx.Request("POST", "https://gateway.local/test")
    send = AsyncMock(return_value=httpx.Response(200, json={"id": "x-1"}, request=request))
    monkeypatch.setattr(tools, "_send_gateway_request", send)
    monkeypatch.setattr(tools, "get_client", lambda: AsyncMock())
    tools.clear_tool_cache()
    yield send
    tools.clear_tool_cache()


@pytest.mark.parametrize("actor", ["chat", "automation", "think"])
def test_decide_blocks_a_call_outside_the_actors_tool_set(actor):
    """An out-of-set call blocks for every actor, and the reason names the tool and the actor."""
    call = tool_call(tool="create_event", actor=actor, in_actor_tools=False)
    assert decide(call) == Decision("block", f"create_event is not in {actor}'s tool set")


@pytest.mark.parametrize(
    "over",
    [
        {"in_sensitive_tools": True, "tool": "send_email"},
        {"cls": None},
        {"cls": "irreversible"},
        {"outward": True},
        {"tainted": True, "egress": True, "cls": "read"},
    ],
)
def test_the_tool_set_rule_comes_before_every_pause_rule(over):
    """A call that would pause for any reason blocks instead when it is outside the tool set."""
    call = tool_call(actor="think", in_actor_tools=False, **over)
    assert decide(tool_call(actor="think", **over)).verdict == "pause"
    assert decide(call).verdict == "block"
    assert decide(call).reason == f"{call.tool} is not in think's tool set"


@pytest.mark.parametrize("actor", ["chat", "automation", "think"])
@pytest.mark.parametrize(
    "over",
    [
        {},
        {"tool": "get_events", "cls": "read"},
        {"in_sensitive_tools": True, "tool": "send_email"},
        {"outward": True},
        {"tainted": True, "egress": True, "cls": "read"},
    ],
)
def test_a_call_inside_the_tool_set_is_decided_as_before(actor, over):
    """in_actor_tools=True gives the same verdict as leaving the field out."""
    assert decide(tool_call(actor=actor, in_actor_tools=True, **over)) == decide(
        tool_call(actor=actor, **over)
    )


async def test_a_think_call_outside_think_tools_is_refused_and_recorded(gateway, recorded_rows):
    """think asking for create_event is refused, not sent, and leaves one failed block row."""
    assert "create_event" not in tools.THINK_TOOLS
    result = await tools.execute_tool("create_event", EVENT, THINK)
    assert result.status == "error"
    assert result.ran is False
    assert result.content == "Not run: create_event is not in think's tool set."
    gateway.assert_not_called()
    [row] = recorded_rows
    assert (row["actor"], row["tool"], row["decision"], row["status"]) == (
        "think",
        "create_event",
        "block",
        "failed",
    )
    assert row["reason"] == "create_event is not in think's tool set"
    assert row["result_summary"] == result.content


async def test_a_think_read_outside_think_tools_is_refused_and_recorded(gateway, recorded_rows):
    """A plain read that is not in THINK_TOOLS is refused too, and the refusal is recorded."""
    assert "list_tags" not in tools.THINK_TOOLS
    result = await tools.execute_tool("list_tags", {}, THINK)
    assert result.status == "error"
    assert result.content == "Not run: list_tags is not in think's tool set."
    gateway.assert_not_called()
    [row] = recorded_rows
    assert (row["tool"], row["decision"], row["status"]) == ("list_tags", "block", "failed")


async def test_a_think_run_asking_for_send_email_is_refused_not_held(
    gateway, recorded_rows, memory_record
):
    """send_email is sensitive but outside think's set, so it blocks: no hold, no approval."""
    assert "send_email" not in tools.THINK_TOOLS
    result = await tools.execute_tool("send_email", EMAIL, THINK)
    assert result.status == "error"
    assert result.content == "Not run: send_email is not in think's tool set."
    gateway.assert_not_called()
    assert memory_record.holds == []
    assert memory_record.approvals == {}
    [row] = recorded_rows
    assert (row["decision"], row["status"]) == ("block", "failed")


async def test_a_think_call_inside_think_tools_runs_as_before(gateway, recorded_rows):
    """create_task is in THINK_TOOLS, so think still runs it and records it done."""
    assert "create_task" in tools.THINK_TOOLS
    result = await tools.execute_tool("create_task", TASK, THINK)
    assert result.status == "success"
    gateway.assert_called_once()
    [row] = recorded_rows
    assert (row["tool"], row["decision"], row["status"]) == ("create_task", "allow", "done")


@pytest.mark.parametrize("ctx", [CHAT, AUTOMATION], ids=["chat", "automation"])
async def test_chat_and_automation_still_run_create_event(gateway, recorded_rows, ctx):
    """Actors with no tool-set map keep every tool: create_event runs and is recorded done."""
    result = await tools.execute_tool("create_event", EVENT, ctx)
    assert result.status == "success"
    gateway.assert_called_once()
    [row] = recorded_rows
    assert (row["actor"], row["decision"], row["status"]) == (ctx.actor, "allow", "done")


def test_check_call_marks_think_calls_outside_think_tools_as_blocked():
    """check_call, the pure verdict, blocks think's create_event and allows chat's."""
    assert tools.check_call("create_event", EVENT, THINK) == Decision(
        "block", "create_event is not in think's tool set"
    )
    assert tools.check_call("create_event", EVENT, CHAT).verdict == "allow"
