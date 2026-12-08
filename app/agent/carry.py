"""What a new main stretch carries over from the stretches before it."""

import json
import uuid
from dataclasses import dataclass
from datetime import datetime

from app.agent import conversation
from app.db import get_pool

TURNS = 5
STRETCHES = 3
SIDE_CHARS = 1200
SUMMARY_QUIET_MINUTES = 20

NOTE = "note"
SCREEN_HEADER = "[On screen]"
TIME_FORMAT = "%a %d %b %H:%M"
HEADER = (
    "## Earlier in this conversation\n"
    "Carried over from before this part of the conversation began. "
    "It is background, not a new message."
)


@dataclass(frozen=True)
class PastStretch:
    id: uuid.UUID
    started_at: datetime
    ended_at: datetime
    summary: str | None
    closed_by: str | None
    last_user_at: datetime | None
    rows: list[dict]


def _text(content) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(b["text"] for b in content if b.get("type") == "text")


def _starts_exchange(row: dict) -> bool:
    if row["role"] != "user":
        return False
    content = row["content"]
    if isinstance(content, str):
        return True
    types = {b.get("type") for b in content}
    return "text" in types and "tool_result" not in types


def _without_screen(text: str) -> str:
    lines = text.split("\n")
    for start in range(min(2, len(lines))):
        if lines[start] == SCREEN_HEADER:
            end = start + 1
            while end < len(lines) and lines[end].startswith(("- ", "* ")):
                end += 1
            return "\n".join(lines[:start] + lines[end:])
    return text


def _cut(text: str) -> str:
    return text if len(text) <= SIDE_CHARS else text[:SIDE_CHARS] + "…"


def _exchanges(stretch: PastStretch) -> list[tuple[str, list[str]]]:
    found: list[tuple[str, list[str]]] = []
    for row in stretch.rows:
        if row.get("kind") == NOTE:
            continue
        if _starts_exchange(row):
            found.append((_without_screen(_text(row["content"])), []))
        elif row["role"] == "assistant" and found:
            text = _text(row["content"])
            if text:
                found[-1][1].append(text)
    return found


def _notices(previous: PastStretch) -> list[str]:
    since = previous.last_user_at
    return [
        _text(row["content"])
        for row in previous.rows
        if row.get("kind") == NOTE and (since is None or row["timestamp"] > since)
    ]


def render(past: list[PastStretch]) -> str | None:
    """The carry block for a stretch opened after `past` (newest first), or None when empty."""
    past = past[:STRETCHES]
    if not past:
        return None
    sections: list[str] = []
    if past[0].closed_by != conversation.CLOSED_BY_FRESH:
        summaries = [
            f"- {s.started_at.strftime(TIME_FORMAT)} to {s.ended_at.strftime(TIME_FORMAT)}:"
            f" {s.summary}"
            for s in reversed(past)
            if s.summary
        ]
        if summaries:
            sections.append("### Summaries of earlier parts\n" + "\n".join(summaries))
        exchanges = [e for s in reversed(past) for e in _exchanges(s)][-TURNS:]
        if exchanges:
            lines = []
            for user, replies in exchanges:
                lines.append(f"Pryce: {_cut(user)}")
                if replies:
                    reply = "\n".join(replies)
                    lines.append(f"Sazed: {_cut(reply)}")
            sections.append("### The last exchanges\n" + "\n".join(lines))
    notices = _notices(past[0])
    if notices:
        sections.append(
            "### Notices since Pryce last spoke\n" + "\n".join(f"- {n}" for n in notices)
        )
    if not sections:
        return None
    return "\n\n".join([HEADER, *sections])


class PgPastSource:
    async def past(self, before: uuid.UUID, limit: int) -> list[PastStretch]:
        pool = get_pool()
        stretches = await pool.fetch(
            "SELECT id, created_at, closed_at, closed_by, last_user_at, stretch_summary"
            " FROM sessions WHERE conversation = 'main'"
            " AND (created_at, id) < (SELECT created_at, id FROM sessions WHERE id = $1)"
            " ORDER BY created_at DESC, id DESC LIMIT $2",
            before,
            limit,
        )
        rows = await pool.fetch(
            "SELECT session_id, role, content, kind, timestamp FROM messages"
            " WHERE session_id = ANY($1::uuid[]) ORDER BY timestamp",
            [s["id"] for s in stretches],
        )
        by_stretch: dict[uuid.UUID, list[dict]] = {s["id"]: [] for s in stretches}
        for r in rows:
            by_stretch[r["session_id"]].append(
                {
                    "role": r["role"],
                    "content": json.loads(r["content"]),
                    "kind": r["kind"],
                    "timestamp": r["timestamp"],
                }
            )
        return [_past(s, by_stretch[s["id"]]) for s in stretches]


def _past(stretch, rows: list[dict]) -> PastStretch:
    return PastStretch(
        id=stretch["id"],
        started_at=stretch["created_at"],
        ended_at=rows[-1]["timestamp"] if rows else stretch["closed_at"] or stretch["created_at"],
        summary=stretch["stretch_summary"],
        closed_by=stretch["closed_by"],
        last_user_at=stretch["last_user_at"],
        rows=rows,
    )


source = PgPastSource()


async def load_past(before: uuid.UUID) -> list[PastStretch]:
    return await source.past(before, STRETCHES)


async def write(stretch_id: uuid.UUID) -> None:
    await conversation.store.set_carry(stretch_id, render(await load_past(stretch_id)))
