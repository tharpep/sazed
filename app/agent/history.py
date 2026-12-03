"""Keep a stored conversation valid for the Messages API, whatever state a cut-off turn left it in.

The rules come from https://platform.claude.com/docs/en/agents-and-tools/tool-use/handle-tool-calls
(tool_result blocks immediately after their tool_use, results first in the user message) and the
Messages API reference (alternating roles; consecutive same-role turns are combined).
"""

import logging
from typing import Any

logger = logging.getLogger(__name__)

INTERRUPTED = (
    "Interrupted: this tool call's result was never recorded, so whether it ran is unknown. "
    "Check before repeating it."
)

Message = dict[str, Any]


def interrupted_result(tool_use_id: str) -> dict[str, Any]:
    return {
        "type": "tool_result",
        "tool_use_id": tool_use_id,
        "content": INTERRUPTED,
        "is_error": True,
    }


def _blocks(content: Any) -> list[dict[str, Any]]:
    return [{"type": "text", "text": content}] if isinstance(content, str) else list(content)


def merge_same_role(messages: list[Message]) -> list[Message]:
    """Join back-to-back messages from the same role into one.

    A worker job that finishes after its turn ended appends Sazed's note about it as an extra
    assistant message (app/jobs/service.py session_note), right after Sazed's own reply; the
    API needs roles to alternate.
    """
    merged: list[Message] = []
    for m in messages:
        if merged and merged[-1]["role"] == m["role"]:
            merged[-1] = {
                "role": m["role"],
                "content": _blocks(merged[-1]["content"]) + _blocks(m["content"]),
            }
        else:
            merged.append(m)
    return merged


def _tool_use_ids(message: Message | None) -> list[str]:
    if message is None or message["role"] != "assistant" or isinstance(message["content"], str):
        return []
    return [b["id"] for b in message["content"] if b.get("type") == "tool_use"]


def _is_empty(content: Any) -> bool:
    return not content.strip() if isinstance(content, str) else not content


def _pair_results(messages: list[Message], fixes: list[str], copies: list[str]) -> list[Message]:
    out: list[Message] = []
    for m in messages:
        expected = _tool_use_ids(out[-1] if out else None)
        if m["role"] != "user" or (isinstance(m["content"], str) and not expected):
            out.append(m)
            continue
        blocks = _blocks(m["content"])
        kept: dict[str, dict[str, Any]] = {}
        others = []
        for b in blocks:
            if b.get("type") != "tool_result":
                others.append(b)
            elif b["tool_use_id"] in expected and b["tool_use_id"] not in kept:
                kept[b["tool_use_id"]] = b
            elif kept.get(b["tool_use_id"]) == b:
                copies.append(f"dropped a second copy of tool_result {b['tool_use_id']}")
            elif b["tool_use_id"] in kept:
                fixes.append(f"dropped a second, different tool_result for {b['tool_use_id']}")
            else:
                fixes.append(f"dropped tool_result {b['tool_use_id']} with no tool_use before it")
        for tid in expected:
            if tid not in kept:
                kept[tid] = interrupted_result(tid)
                fixes.append(f"added interrupted result for tool_use {tid}")
        repaired = list(kept.values()) + others
        n_results = len(blocks) - len(others)
        if any(b.get("type") != "tool_result" for b in blocks[:n_results]):
            fixes.append("moved tool_result blocks ahead of text")
        if repaired == blocks:
            out.append(m)
        elif repaired:
            out.append({"role": "user", "content": repaired})
        else:
            fixes.append("dropped a user message left empty")
    tail = _tool_use_ids(out[-1] if out else None)
    if tail:
        fixes.extend(f"added interrupted result for tool_use {tid}" for tid in tail)
        out.append({"role": "user", "content": [interrupted_result(tid) for tid in tail]})
    return out


def repair_history(messages: list[Message], session_id: Any) -> list[Message]:
    """Return `messages` made valid for the API; the same list object when nothing needed fixing.

    Valid history is returned untouched so the prompt cache prefix stays byte-identical.
    """
    fixes: list[str] = []
    kept = [m for m in messages if m["role"] != "assistant" or not _is_empty(m["content"])]
    if len(kept) != len(messages):
        fixes.append(f"dropped {len(messages) - len(kept)} empty assistant message(s)")
    merged = merge_same_role(kept)
    if len(merged) != len(kept):
        fixes.append(f"merged {len(kept) - len(merged)} same-role message(s)")
    copies: list[str] = []
    paired = _pair_results(merged, fixes, copies)
    # Dropping a user message that held only orphan results can leave two assistants adjacent.
    out = merge_same_role(paired)
    if len(out) != len(paired):
        fixes.append(f"merged {len(paired) - len(out)} same-role message(s)")
    if not fixes and not copies:
        return messages
    if fixes:
        logger.warning(f"session {session_id}: repaired history: {'; '.join(fixes + copies)}")
    else:
        # An identical second row comes from a cancel landing while the results insert commits;
        # nothing the model sees changes, so it is not worth a warning on every later turn.
        logger.info(f"session {session_id}: repaired history: {'; '.join(copies)}")
    return out
