"""What gets used: page opens, notes saved and buzzes, by New York week."""

import asyncio
import logging
import re
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.notes import client as notes
from app.notes.client import NotesError
from app.use import store

logger = logging.getLogger(__name__)

LOCAL = ZoneInfo("America/New_York")
DEVICES = ("phone", "pc", "wall")
OWN_FOLDERS = ["inbox", "notes"]
NOTES_AT_ONCE = 200
NOTES_WAIT_S = 6
SOURCES = {"iphone": "share", "pc": "key"}
WAYS = ("share", "key", "typed", "link")
BUZZ_STEPS = ("reached", "opened", "wrong")
_ONE_LINK = re.compile(r"<?https?://[^\s<>]+>?", re.IGNORECASE)


def now() -> datetime:
    return datetime.now(LOCAL)


async def count(page: str, device: str) -> None:
    await store.add(now().date(), page, device)


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, LOCAL)


def _by_page(rows: list) -> dict[str, dict[str, int]]:
    pages: dict[str, dict[str, int]] = {}
    for row in rows:
        pages.setdefault(row["page"], dict.fromkeys(DEVICES, 0))[row["device"]] = row["opens"]
    return pages


def _day(at: str) -> date:
    moment = datetime.fromisoformat(at)
    return moment.replace(tzinfo=moment.tzinfo or UTC).astimezone(LOCAL).date()


def _way(note: dict[str, Any]) -> str | None:
    """How the note was saved, or None for a source that isn't counted."""
    source = note.get("source")
    if source != "console":
        return SOURCES.get(source)
    text = (note.get("excerpt") or "").strip()
    return "link" if not note.get("images") and _ONE_LINK.fullmatch(text) else "typed"


async def _saved(start: date) -> list[tuple[date, str]]:
    """Counted notes, paged newest first until one is older than `start` or the list ends."""
    found: dict[str, tuple[date, str]] = {}
    offset = 0
    while True:
        listing = await notes.list_notes(folder=OWN_FOLDERS, limit=NOTES_AT_ONCE, offset=offset)
        for note in listing["notes"]:
            if way := _way(note):
                found[note["path"]] = (_day(note["time"]), way)
        offset += len(listing["notes"])
        ended = not listing["notes"] or offset >= listing["total"]
        if ended or any(day < start for day, _ in found.values()):
            return list(found.values())


async def _notes(today: date, start: date, before: date) -> dict[str, Any] | None:
    try:
        async with asyncio.timeout(NOTES_WAIT_S):
            saved = await _saved(before)
    except (NotesError, TimeoutError, ValueError):
        logger.warning("Use counts go without the notes", exc_info=True)
        return None

    def week(first: date, last: date) -> dict[str, int]:
        ways = Counter(way for day, way in saved if first <= day <= last)
        return {way: ways[way] for way in WAYS}

    older = any(day < before for day, _ in saved)
    return {
        "now": week(start, today),
        "before": week(before, start - timedelta(days=1)) if older else None,
    }


async def _buzzes(today: date, start: date, before: date) -> dict[str, Any]:
    async def week(first: date, end: date) -> dict[str, int]:
        row = await store.buzzes(_midnight(first), _midnight(end))
        return {step: row[step] for step in BUZZ_STEPS}

    oldest = await store.oldest_buzz()
    older = oldest is not None and oldest.astimezone(LOCAL).date() <= before
    return {
        "now": await week(start, today + timedelta(days=1)),
        "before": await week(before, start) if older else None,
    }


async def week() -> dict[str, Any]:
    today = now().date()
    start = today - timedelta(days=6)
    before = start - timedelta(days=7)
    first = await store.first_day()
    earlier = None
    if first is not None and first <= before:
        earlier = _by_page(await store.opens(before, start - timedelta(days=1)))
    return {
        "from": (max(first, start) if first else today).isoformat(),
        "to": today.isoformat(),
        "opens": {"now": _by_page(await store.opens(start, today)), "before": earlier},
        "notes": await _notes(today, start, before),
        "buzzes": await _buzzes(today, start, before),
    }
