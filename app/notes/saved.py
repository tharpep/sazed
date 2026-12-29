"""After a save from outside the console: filing the note, and naming a repeat's first save."""

import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from app.automations.models import DEFAULT_TIMEZONE
from app.notes.links import look_soon
from app.notes.service import file_note

logger = logging.getLogger(__name__)


async def file_then_look(path: str) -> None:
    try:
        await file_note(path)
    except Exception:
        logger.warning("A saved note stays in the inbox for the sweep", exc_info=True)
    look_soon()


def first_saved(first: dict) -> str:
    """When, and under which topic, a link was first saved: "December 2, under Games list"."""
    zone = ZoneInfo(DEFAULT_TIMEZONE)
    when = datetime.fromisoformat(first["captured"]).astimezone(zone)
    year = f", {when.year}" if when.year != datetime.now(zone).year else ""
    under = f", under {first['topic']}" if first.get("topic") else ""
    return f"{when:%B} {when.day}{year}{under}"
