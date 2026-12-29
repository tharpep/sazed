"""Routes for the iPhone Shortcuts: plain text back, so a Shortcut can show or speak any answer."""

import asyncio
import logging
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import PlainTextResponse

from app import notices
from app.agent import writer
from app.agent.loop import CONFIRMED, run_turn
from app.automations.models import DEFAULT_TIMEZONE
from app.notes import client
from app.notes.client import NotesError
from app.notes.links import look_soon
from app.notes.service import file_note

router = APIRouter(default_response_class=PlainTextResponse)
logger = logging.getLogger(__name__)

DEVICE = "phone:shortcut"
NOTE_CHARS = 100_000
SAVE_TRIES = 2
SAVE_SECONDS = 22.0
ANSWER_SECONDS = 40.0

CONFIRMED_ALOUD = "Confirmed. What came of it is in Chat."
NO_ANSWER = "I don't have an answer for that."
BUSY = "I'm still busy with another reply. Try again in a moment."
FAILED = "Something went wrong and I couldn't answer."

_background: set[asyncio.Task] = set()
_asking: asyncio.Task | None = None


def _say(text: str, status: int = 200) -> PlainTextResponse:
    return PlainTextResponse(text, status_code=status)


async def _sent_text(request: Request) -> str:
    """The body's text, or "" for anything a Shortcut sends that is not text."""
    try:
        body = await request.json()
    except ValueError:
        return ""
    text = body.get("text") if isinstance(body, dict) else None
    if isinstance(text, list):
        text = "\n".join(part for part in text if isinstance(part, str))
    return text.strip() if isinstance(text, str) else ""


async def _file(path: str) -> None:
    try:
        await file_note(path)
    except Exception:
        logger.warning("A phone note stays in the inbox for the sweep", exc_info=True)
    await look_soon()


def _saved_before(first: dict) -> str:
    """Says when, and under which topic, a link was first saved."""
    zone = ZoneInfo(DEFAULT_TIMEZONE)
    when = datetime.fromisoformat(first["captured"]).astimezone(zone)
    year = f", {when.year}" if when.year != datetime.now(zone).year else ""
    under = f", under {first['topic']}" if first.get("topic") else ""
    return f"You already saved this on {when:%B} {when.day}{year}{under}."


@router.post("/note")
async def save_note(request: Request, background: BackgroundTasks) -> PlainTextResponse:
    text = await _sent_text(request)
    if not text:
        return _say("Not saved: no text was sent.", 400)
    if len(text) > NOTE_CHARS:
        return _say("Not saved: that is too long for one note.", 413)
    capture_id = str(uuid.uuid4())
    unsure = False
    for _ in range(SAVE_TRIES):
        try:
            saved = await asyncio.wait_for(
                client.capture(text, source="iphone", capture_id=capture_id), SAVE_SECONDS
            )
        except NotesError as exc:
            logger.warning("A phone note was not confirmed: %s %s", exc.status, exc.detail)
            if exc.status < 500 and not unsure:
                return _say("Not saved: your notes refused it.", 502)
        except Exception:
            logger.exception("A phone note was not confirmed")
        else:
            if saved.get("repeat"):
                return _say(_saved_before(saved))
            background.add_task(_file, saved["path"])
            return _say("Saved to your notes.")
        unsure = True
    return _say("I couldn't confirm that was saved. Check your notes before sending it again.", 502)


async def _answer(question: str) -> tuple[str, int]:
    try:
        _, answer = await run_turn(None, question, "voice", DEFAULT_TIMEZONE, device=DEVICE)
    except writer.ConversationBusy:
        return BUSY, 409
    except Exception:
        logger.exception("A phone question failed")
        return FAILED, 500
    # The text after it is the tool's raw result, which Chat keeps.
    if answer.startswith(CONFIRMED):
        return CONFIRMED_ALOUD, 200
    return answer or NO_ANSWER, 200


async def _send_late(asking: asyncio.Task) -> None:
    answer, _ = await asking
    await notices.notify_simple("routine", "Sazed's answer", answer, retry=True)


@router.post("/ask")
async def ask(request: Request) -> PlainTextResponse:
    global _asking
    question = await _sent_text(request)
    if not question:
        return _say("I didn't hear a question.", 400)
    # A second turn from the same device would stop the first one (writer.Lease.replaced_by).
    if _asking is not None and not _asking.done():
        return _say("I'm still working on your last question. Try again in a moment.", 409)
    asking = _asking = asyncio.create_task(_answer(question))
    done, _ = await asyncio.wait({asking}, timeout=ANSWER_SECONDS)
    if done:
        return _say(*asking.result())
    late = asyncio.create_task(_send_late(asking))
    _background.add(late)
    late.add_done_callback(_background.discard)
    return _say("I'm still working on that. I'll send the answer to your phone.", 202)
