"""Opens the links in Pryce's notes that are due, and keeps what each page says beside the note."""

import asyncio
import logging

from app.notes import client
from app.notes.client import NotesError

logger = logging.getLogger(__name__)

AT_ONCE = 3
PER_LOOK = 10

_looking = asyncio.Lock()


async def _look_at(link: dict, turn: asyncio.Semaphore) -> bool:
    async with turn:
        try:
            page = await client.open_link(link["url"], link["picture"])
            await client.put_link(link["url"], page)
        except NotesError as exc:
            logger.warning("A saved link could not be read: %s %s", exc.status, exc.detail)
            return False
        return True


async def look_at_links(limit: int = PER_LOOK) -> int:
    """Open the links that are due; returns how many were read. One look runs at a time."""
    async with _looking:
        due = await client.links_due(limit)
        turn = asyncio.Semaphore(AT_ONCE)
        return sum(await asyncio.gather(*(_look_at(link, turn) for link in due)))


async def look_soon() -> None:
    """The look after a save; what it misses waits for the sweep."""
    try:
        await look_at_links()
    except NotesError as exc:
        logger.warning("Saved links wait for the sweep: %s %s", exc.status, exc.detail)
