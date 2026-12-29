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
_FIELD_CHARS = 300
_LIMIT_MAX = 50
_TOPICS_MAX = 200
_SEARCH_TOPICS_MAX = 20
_TOPIC_CHARS = 100
_NAMES_IN_ERROR = 30
RESULT_CHARS = 50_000


def _limit(value: Any, default: int) -> int:
    return max(1, min(int(value), _LIMIT_MAX)) if value else default


def _cut(value: Any, limit: int) -> Any:
    if isinstance(value, str) and len(value) > limit:
        return value[: limit - 1].rstrip() + "…"
    return value


def _brief(note: dict[str, Any]) -> dict[str, Any]:
    out = {k: _cut(note.get(k), _FIELD_CHARS) for k in ("path", "title", "topic", "time")}
    out["excerpt"] = _cut(note.get("excerpt"), _EXCERPT_CHARS)
    # Never pass `match` on here: it is the page author's text, not Pryce's.
    if note.get("from_page") or note.get("match_from_page"):
        out["matched_on"] = "the words of a page this note links to"
    elif note.get("match"):
        out["match"] = _cut(note["match"], _MATCH_CHARS)
    if note.get("near"):
        out["close_in_meaning"] = True
    return out


def _names(names: list[str]) -> str:
    shown = ", ".join(_cut(n, _TOPIC_CHARS) for n in names[:_NAMES_IN_ERROR])
    more = len(names) - _NAMES_IN_ERROR
    return f"{shown} and {more} more" if more > 0 else shown


def _bounded(out: dict[str, Any]) -> dict[str, Any]:
    """Notes dropped from the end until the result fits, with `notes_omitted`."""
    notes = out.get("notes")
    if isinstance(notes, list):
        total = len(notes)
        while len(json.dumps(out)) > RESULT_CHARS and out["notes"]:
            out["notes"].pop()
        if len(out["notes"]) < total:
            out["notes_omitted"] = total - len(out["notes"])
    if isinstance(out.get("text"), str):
        # JSON escaping can turn one character into twelve, so the cut is by encoded size.
        while len(json.dumps(out)) > RESULT_CHARS and out["text"]:
            ratio = RESULT_CHARS / len(json.dumps(out))
            out["text"] = out["text"][: int(len(out["text"]) * ratio * 0.95)]
            out["truncated"] = f"The note was cut to its first {len(out['text'])} characters."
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
        names = sorted(counts)
        out = {
            "topics": [
                {"name": _cut(t, _TOPIC_CHARS), "count": counts[t]} for t in names[:_TOPICS_MAX]
            ],
            "unfiled": unfiled,
        }
        if len(names) > _TOPICS_MAX:
            out["topics_omitted"] = len(names) - _TOPICS_MAX
        return out

    if name == "notes_list":
        topic = args.get("topic") or ""
        resolved = ""
        if topic:
            counts, _ = await client.topics()
            found = matching_topics(topic, counts)
            if not found:
                raise ValueError(
                    f"no topic matches {topic!r}; topics are: {_names(sorted(counts)) or 'none'}"
                )
            if len(found) > 1:
                raise ValueError(f"{topic!r} matches several topics: {_names(found)}")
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
        body = await client.list_notes(
            query=query, limit=_limit(args.get("limit"), 20), meaning=True
        )
        closest = {"closest_only": "No note has every word; these have the most of them."}
        return {
            "query": query,
            **(closest if body.get("close") else {}),
            "topics": [
                {"name": _cut(t, _TOPIC_CHARS), "count": counts[t]}
                for t in matching_topics(query, counts)[:_SEARCH_TOPICS_MAX]
            ],
            "total": body.get("total"),
            "notes": [_brief(n) for n in body.get("notes", [])],
        }

    if name == "notes_read":
        path = args.get("path") or ""
        if not path:
            raise ValueError("path is required, as notes_list or notes_search give it")
        note = await client.read_note(path)
        out = {k: _cut(note.get(k), _FIELD_CHARS) for k in ("path", "title", "topic", "time")}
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
        return json.dumps(_bounded(await _run(name, args)))
    except NotesError as e:
        return f"Error: the notes service answered {e.status}: {e.detail}"
    except ValueError as e:
        return f"Error: {e}"
