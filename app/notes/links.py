"""Opens the links in Pryce's notes that are due, and keeps what each page says beside the note."""

import asyncio
import logging

from app.lists import facts, setup
from app.notes import client
from app.notes.client import NotesError

logger = logging.getLogger(__name__)

AT_ONCE = 3
PER_LOOK = 10
# Pinned by test_a_page_that_breaks_the_opener_is_recorded_so_it_cannot_block_the_rest.
PAGE_AT_FAULT = frozenset({422, 500, 502})

_looking = asyncio.Lock()
_soon: asyncio.Task | None = None
_next: asyncio.Task | None = None


async def opened(link: dict) -> dict:
    try:
        return await client.open_link(link["url"], link["picture"])
    except NotesError as exc:
        if exc.status not in PAGE_AT_FAULT:
            raise
        logger.warning("A saved link could not be read: %s %s", exc.status, exc.detail)
        return {"state": "blocked"}


async def _look_at(link: dict, turn: asyncio.Semaphore) -> bool:
    async with turn:
        try:
            await client.put_link(link["url"], await opened(link))
        except Exception:
            logger.warning("A saved link waits for the next look", exc_info=True)
            return False
        return True


async def look_at_links(limit: int = PER_LOOK) -> int:
    """Open the links that are due; returns how many were read. One look runs at a time."""
    async with _looking:
        due = await client.links_due(limit)
        turn = asyncio.Semaphore(AT_ONCE)
        return sum(await asyncio.gather(*(_look_at(link, turn) for link in due)))


async def sweep_links() -> int:
    """The sweep's look, skipped while another runs so filing never waits for it."""
    return 0 if _looking.locked() else await look_at_links()


async def keep_lists() -> None:
    """Set up the lists that need it, then read their pages' facts; a failure is only logged."""
    async with facts.reading:
        try:
            found = await client.lists()
            if await setup.set_up_lists(found):
                found = await client.lists()
            await facts.read_facts(found)
        except Exception:
            logger.warning("Lists wait for the next look", exc_info=True)


async def sweep_lists() -> None:
    """The sweep's turn at the lists, skipped while another runs."""
    if not facts.reading.locked():
        await keep_lists()


async def _look_after(earlier: asyncio.Task | None) -> None:
    if earlier is not None:
        await asyncio.wait({earlier})
    try:
        await look_at_links()
    except Exception:
        logger.warning("Saved links wait for the sweep", exc_info=True)
    await keep_lists()


async def stop() -> None:
    """Stop the looks still running; their links stay due."""
    tasks = [task for task in (_soon, _next) if task and not task.done()]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def look_soon() -> None:
    """Start a look after a save, with at most one more waiting behind it."""
    global _soon, _next
    if _soon is None or _soon.done():
        _soon = asyncio.create_task(_look_after(None))
    elif _next is None or _next.done():
        _next = asyncio.create_task(_look_after(_soon))
