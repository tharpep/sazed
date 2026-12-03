"""Handlers for Sazed's notes read tools (INTERNAL; definitions live in agent/tools.py).

Pryce's notes live in the notes service behind the gateway's /vault routes, not in the knowledge
base. Topic names are matched without case, and a part of a name finds the topic, so "thor"
finds "Thor Pro".
"""

import json
from typing import Any

from app.notes import client
from app.notes.client import NotesError

NOTES_TOOL_NAMES = frozenset({"notes_topics", "notes_list", "notes_search", "notes_read"})

_EXCERPT_CHARS = 300
_MATCH_CHARS = 200
_TEXT_CHARS = 20_000
_LIMIT_MAX = 50


def _limit(value: Any, default: int) -> int:
    return max(1, min(int(value), _LIMIT_MAX)) if value else default


def _cut(value: Any, limit: int) -> Any:
    if isinstance(value, str) and len(value) > limit:
        return value[: limit - 1].rstrip() + "…"
    return value


def _brief(note: dict[str, Any]) -> dict[str, Any]:
    out = {k: note.get(k) for k in ("path", "title", "topic", "time")}
    out["excerpt"] = _cut(note.get("excerpt"), _EXCERPT_CHARS)
    if note.get("match"):
        out["match"] = _cut(note["match"], _MATCH_CHARS)
    return out


def matching_topics(name: str, topics: dict[str, int]) -> list[str]:
    """Topics whose name equals `name` ignoring case, else those that contain it."""
    wanted = name.strip().casefold()
    if not wanted:
        return []
    exact = [t for t in topics if t.casefold() == wanted]
    return exact or sorted(t for t in topics if wanted in t.casefold())


async def _run(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "notes_topics":
        counts, unfiled = await client.topics()
        return {
            "topics": [{"name": t, "count": n} for t, n in sorted(counts.items())],
            "unfiled": unfiled,
        }

    if name == "notes_list":
        topic = args.get("topic") or ""
        resolved = ""
        if topic:
            counts, _ = await client.topics()
            found = matching_topics(topic, counts)
            if not found:
                raise ValueError(
                    f"no topic matches {topic!r}; topics are: {', '.join(sorted(counts)) or 'none'}"
                )
            if len(found) > 1:
                raise ValueError(f"{topic!r} matches several topics: {', '.join(found)}")
            resolved = found[0]
        body = await client.list_notes(topic=resolved, limit=_limit(args.get("limit"), 20))
        return {
            "topic": resolved or None,
            "total": body.get("total"),
            "notes": [_brief(n) for n in body.get("notes", [])],
        }

    if name == "notes_search":
        query = (args.get("query") or "").strip()
        if not query:
            raise ValueError("query is required")
        counts, _ = await client.topics()
        body = await client.list_notes(query=query, limit=_limit(args.get("limit"), 20))
        return {
            "query": query,
            "topics": [{"name": t, "count": counts[t]} for t in matching_topics(query, counts)],
            "total": body.get("total"),
            "notes": [_brief(n) for n in body.get("notes", [])],
        }

    if name == "notes_read":
        path = args.get("path") or ""
        if not path:
            raise ValueError("path is required, as notes_list or notes_search give it")
        note = await client.read_note(path)
        out = {k: note.get(k) for k in ("path", "title", "topic", "time")}
        text = note.get("text") or ""
        out["text"] = text[:_TEXT_CHARS]
        if len(text) > _TEXT_CHARS:
            out["truncated"] = (
                f"The note is {len(text)} characters; the first {_TEXT_CHARS} are here."
            )
        return out

    raise ValueError(f"unknown notes tool {name}")


async def handle(name: str, args: dict[str, Any]) -> str:
    try:
        return json.dumps(await _run(name, args))
    except NotesError as e:
        return f"Error: the notes service answered {e.status}: {e.detail}"
    except ValueError as e:
        return f"Error: {e}"
