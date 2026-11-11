"""The AG-UI translator (app/agent/agui.py) driven by a fake legacy stream, with the ordering rules
of the reference client's verify.ts checked on every output."""

import json

import pytest

from app.agent import agui

THREAD = "11111111-1111-1111-1111-111111111111"


def sse(event, /, **data):
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


async def stream(*chunks):
    for chunk in chunks:
        yield chunk


async def translate(*chunks):
    out = []
    async for frame in agui.to_agui(stream(*chunks), THREAD, run_id="run-1"):
        assert frame.startswith("data: ") and frame.endswith("\n\n") and "event:" not in frame
        out.append(json.loads(frame[6:]))
    return out


def types(events):
    return [e["type"] for e in events]


def check_order(events):
    """verify.ts: RUN_STARTED first, START/CONTENT/END order, nothing open at RUN_FINISHED."""
    assert events[0]["type"] == "RUN_STARTED"
    messages, calls = set(), set()
    for e in events[1:]:
        t = e["type"]
        if t == "TEXT_MESSAGE_START":
            assert e["messageId"] not in messages
            messages.add(e["messageId"])
        elif t == "TEXT_MESSAGE_CONTENT":
            assert e["messageId"] in messages
        elif t == "TEXT_MESSAGE_END":
            messages.remove(e["messageId"])
        elif t == "TOOL_CALL_START":
            assert e["toolCallId"] not in calls
            calls.add(e["toolCallId"])
        elif t in ("TOOL_CALL_ARGS", "TOOL_CALL_END"):
            assert e["toolCallId"] in calls
            if t == "TOOL_CALL_END":
                calls.remove(e["toolCallId"])
        elif t == "RUN_FINISHED":
            assert not messages and not calls
    assert events[-1]["type"] in ("RUN_FINISHED", "RUN_ERROR")
    assert types(events).count("RUN_STARTED") == 1


async def test_text_run():
    events = await translate(
        sse("session", session_id=THREAD), sse("text_delta", text="Hel"),
        sse("text_delta", text="lo"), sse("done"),
    )
    assert types(events) == [
        "RUN_STARTED", "TEXT_MESSAGE_START", "TEXT_MESSAGE_CONTENT", "TEXT_MESSAGE_CONTENT",
        "TEXT_MESSAGE_END", "RUN_FINISHED",
    ]
    assert events[0] == {
        "type": "RUN_STARTED", "threadId": THREAD, "runId": "run-1", "protocolVersion": "1.0",
    }
    assert events[1]["role"] == "assistant"
    assert [e["delta"] for e in events[2:4]] == ["Hel", "lo"]
    assert "outcome" not in events[-1]
    check_order(events)


async def test_parallel_same_name_tools_pair_by_id_and_text_segments_split():
    events = await translate(
        sse("session", session_id=THREAD),
        sse("text_delta", text="Checking."),
        sse("tool_start", name="get_events", id="toolu_a", input={"day": "mon"}),
        sse("tool_start", name="get_events", id="toolu_b", input={"day": "tue"}),
        sse("tool_done", name="get_events", id="toolu_b", status="success", error=None,
            content="B"),
        sse("tool_done", name="get_events", id="toolu_a", status="success", error=None,
            content="A"),
        sse("text_delta", text="Done."),
        sse("done"),
    )
    check_order(events)
    starts = [e for e in events if e["type"] == "TOOL_CALL_START"]
    assert [(e["toolCallId"], e["toolCallName"]) for e in starts] == [
        ("toolu_a", "get_events"), ("toolu_b", "get_events"),
    ]
    first_text = events[1]["messageId"]
    assert all(e["parentMessageId"] == first_text for e in starts)
    args = {
        e["toolCallId"]: json.loads(e["delta"]) for e in events if e["type"] == "TOOL_CALL_ARGS"
    }
    assert args == {"toolu_a": {"day": "mon"}, "toolu_b": {"day": "tue"}}
    results = [(e["toolCallId"], e["content"]) for e in events if e["type"] == "TOOL_CALL_RESULT"]
    assert results == [("toolu_b", "B"), ("toolu_a", "A")]
    text_ids = [e["messageId"] for e in events if e["type"] == "TEXT_MESSAGE_START"]
    assert len(set(text_ids)) == 2


async def test_ui_block_becomes_an_activity_snapshot_tied_to_its_call():
    events = await translate(
        sse("tool_start", name="get_events", id="toolu_a", input={}),
        sse("tool_done", name="get_events", id="toolu_a", status="success", error=None,
            content="x"),
        sse("ui_block", component="EventList", props={"events": []}, id="toolu_a"),
        sse("done"),
    )
    check_order(events)
    card = next(e for e in events if e["type"] == "ACTIVITY_SNAPSHOT")
    assert card == {
        "type": "ACTIVITY_SNAPSHOT", "messageId": "card-toolu_a", "activityType": "sazed-card",
        "content": {"component": "EventList", "props": {"events": []}, "toolCallId": "toolu_a"},
        "replace": True,
    }


async def test_tool_error_result_falls_back_to_the_error_text():
    events = await translate(
        sse("tool_start", name="t", id="toolu_a", input={}),
        sse("tool_done", name="t", id="toolu_a", status="error", error="boom", content=""),
        sse("done"),
    )
    result = next(e for e in events if e["type"] == "TOOL_CALL_RESULT")
    assert result["content"] == "boom"


def test_long_results_are_clipped_with_a_count():
    long = "x" * (agui.RESULT_CAP + 10)
    assert agui.clip(long) == "x" * agui.RESULT_CAP + "\n[truncated 10 chars]"
    assert agui.clip("short") == "short"


async def test_error_closes_open_text_and_ends_the_run():
    events = await translate(
        sse("session", session_id=THREAD), sse("text_delta", text="Hi"),
        sse("error", message="Something went wrong"), sse("done"),
    )
    assert types(events)[-2:] == ["TEXT_MESSAGE_END", "RUN_ERROR"]
    assert events[-1]["message"] == "Something went wrong"
    check_order(events)


async def test_error_before_any_event_still_opens_the_run():
    events = await translate(sse("error", message="setup failed"))
    assert types(events) == ["RUN_STARTED", "RUN_ERROR"]
    assert events[0]["threadId"] == THREAD


async def test_confirmation_pause_finishes_with_an_interrupt_outcome():
    events = await translate(
        sse("session", session_id=THREAD),
        sse("tool_start", name="restart_container", id="toolu_r", input={"id": 5}),
        sse("tool_done", name="restart_container", id="toolu_r",
            status="awaiting_confirmation", error=None, interrupt_id="pa-1"),
        sse("text_delta", text="Restart container 5?"),
        sse("done"),
    )
    check_order(events)
    assert "TOOL_CALL_RESULT" not in types(events)
    assert events[-1]["outcome"] == {
        "type": "interrupt",
        "interrupts": [{
            "id": "pa-1", "reason": "confirmation", "message": "Run restart_container?",
            "toolCallId": "toolu_r", "responseSchema": agui.APPROVAL_SCHEMA,
        }],
    }


async def test_stream_that_stops_silently_is_closed_with_run_error():
    events = await translate(sse("session", session_id=THREAD), sse("text_delta", text="Hi"))
    assert types(events)[-2:] == ["TEXT_MESSAGE_END", "RUN_ERROR"]
    check_order(events)


@pytest.mark.parametrize(
    ("resume", "reply"),
    [
        ([{"interruptId": "a", "status": "resolved", "payload": {"approved": True}}], "yes"),
        ([{"interruptId": "a", "status": "resolved", "payload": {"approved": False}}], "no"),
        ([{"interruptId": "a", "status": "cancelled"}], "no"),
        ([{"interruptId": "a", "status": "resolved", "payload": {"approved": True}},
          {"interruptId": "b", "status": "cancelled"}], "no"),
    ],
)  # fmt: skip
def test_resume_reply(resume, reply):
    assert agui.resume_message(resume) == reply
