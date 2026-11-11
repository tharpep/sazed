"""AG-UI 1.0 output for /chat/stream?protocol=agui.

Translates the legacy Sazed SSE events (session, tool_start, tool_done, ui_block, text_delta, done,
error) into AG-UI events, so the loop stays the single producer. Events are hand-rolled dicts with
the schema's camelCase keys; the spec's objects are closed (unevaluatedProperties: false), so a
misspelt key fails validation rather than passing silently. tests/test_agui.py pins the shapes.
"""

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

PROTOCOL_VERSION = "1.0"
ACTIVITY_TYPE = "sazed-card"

# A tool result goes to the model whole but to the client capped: an email body or a file read can
# run to hundreds of KB, and AG-UI has no way to fetch the rest later.
RESULT_CAP = 4000

APPROVAL_SCHEMA = {
    "type": "object",
    "properties": {"approved": {"type": "boolean"}},
    "required": ["approved"],
}


def clip(content: str) -> str:
    if len(content) <= RESULT_CAP:
        return content
    return content[:RESULT_CAP] + f"\n[truncated {len(content) - RESULT_CAP} chars]"


def _sse(event: dict[str, Any]) -> str:
    # data-only frames, as the reference encoder writes; the type is in the JSON
    return f"data: {json.dumps(event, separators=(',', ':'), ensure_ascii=False)}\n\n"


def _parse(chunk: str) -> tuple[str, dict[str, Any]]:
    name, data = "", "{}"
    for line in chunk.strip().split("\n"):
        if line.startswith("event: "):
            name = line[7:].strip()
        elif line.startswith("data: "):
            data = line[6:]
    return name, json.loads(data)


def _id() -> str:
    return uuid.uuid4().hex


class Translator:
    def __init__(self, thread_id: str, run_id: str | None = None):
        self.thread_id = thread_id
        self.run_id = run_id or _id()
        self.started = False
        self.finished = False
        self.text_id: str | None = None
        # The assistant text a tool call hangs off, so a client groups it into one message.
        self.parent_id: str | None = None
        self.interrupts: list[dict[str, Any]] = []

    def feed(self, name: str, data: dict[str, Any]) -> list[dict[str, Any]]:
        if self.finished:
            return []
        out: list[dict[str, Any]] = []
        if not self.started:
            self.started = True
            out.append({
                "type": "RUN_STARTED", "threadId": self.thread_id, "runId": self.run_id,
                "protocolVersion": PROTOCOL_VERSION,
            })
        if name == "text_delta" and data.get("text"):
            if self.text_id is None:
                self.text_id = self.parent_id = _id()
                out.append({
                    "type": "TEXT_MESSAGE_START", "messageId": self.text_id, "role": "assistant",
                })
            out.append({
                "type": "TEXT_MESSAGE_CONTENT", "messageId": self.text_id, "delta": data["text"],
            })
        elif name == "tool_start":
            out += self._close_text()
            call = {"toolCallId": data["id"]}
            start = {"type": "TOOL_CALL_START", **call, "toolCallName": data["name"]}
            if self.parent_id:
                start["parentMessageId"] = self.parent_id
            # The input is complete when the loop emits tool_start, so the call closes at once;
            # that also keeps it closed if the loop stops before the result arrives.
            out += [
                start,
                {"type": "TOOL_CALL_ARGS", **call, "delta": json.dumps(data.get("input") or {})},
                {"type": "TOOL_CALL_END", **call},
            ]
        elif name == "tool_done":
            self.parent_id = None
            if data["status"] == "awaiting_confirmation":
                self.interrupts.append({
                    "id": data["interrupt_id"],
                    "reason": "confirmation",
                    "message": f"Run {data['name']}?",
                    "toolCallId": data["id"],
                    "responseSchema": APPROVAL_SCHEMA,
                })
            else:
                out.append({
                    "type": "TOOL_CALL_RESULT", "messageId": _id(), "toolCallId": data["id"],
                    "content": data.get("content") or data.get("error") or "", "role": "tool",
                })
        elif name == "ui_block":
            out.append({
                "type": "ACTIVITY_SNAPSHOT", "messageId": f"card-{data['id']}",
                "activityType": ACTIVITY_TYPE,
                "content": {
                    "component": data["component"], "props": data.get("props", {}),
                    "toolCallId": data["id"],
                },
                "replace": True,
            })
        elif name == "error":
            out += self._close_text()
            out.append({"type": "RUN_ERROR", "message": data.get("message", "")})
            self.finished = True
        elif name == "done":
            out += self._close_text()
            finish: dict[str, Any] = {
                "type": "RUN_FINISHED", "threadId": self.thread_id, "runId": self.run_id,
            }
            if self.interrupts:
                finish["outcome"] = {"type": "interrupt", "interrupts": self.interrupts}
            out.append(finish)
            self.finished = True
        return out

    def end(self) -> list[dict[str, Any]]:
        """Close a stream that stopped without done or error (the loop returns silently on a
        client disconnect), so a consumer is never left with an open run."""
        if self.finished:
            return []
        return self.feed("error", {"message": "Stream ended before the run finished"})

    def _close_text(self) -> list[dict[str, Any]]:
        if self.text_id is None:
            return []
        end = {"type": "TEXT_MESSAGE_END", "messageId": self.text_id}
        self.text_id = None
        return [end]


async def to_agui(
    events: AsyncIterator[str], thread_id: str, run_id: str | None = None
) -> AsyncIterator[str]:
    translator = Translator(thread_id, run_id)
    async for chunk in events:
        for event in translator.feed(*_parse(chunk)):
            yield _sse(event)
    for event in translator.end():
        yield _sse(event)


def resume_message(resume: list[dict[str, Any]]) -> str:
    """The reply the confirmation gate reads for a set of resume entries.

    The gate settles every pending action of the session on one reply, so all entries must be
    resolved with approved true to say yes; anything else says no.
    """
    approved = all(
        r.get("status") == "resolved" and (r.get("payload") or {}).get("approved") is True
        for r in resume
    )
    return "yes" if approved else "no"
