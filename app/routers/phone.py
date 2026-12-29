"""Routes for the iPhone Shortcuts: plain text back, so a Shortcut can show or speak any answer."""

import asyncio
import logging

from fastapi import APIRouter, BackgroundTasks
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel

from app.agent import writer
from app.agent.loop import run_turn
from app.automations.models import DEFAULT_TIMEZONE
from app.notes import client
from app.notes.client import NotesError
from app.notes.service import file_note

router = APIRouter(default_response_class=PlainTextResponse)
logger = logging.getLogger(__name__)

DEVICE = "phone:shortcut"
NOTE_CHARS = 100_000
ANSWER_SECONDS = 40.0

_answering: set[asyncio.Task] = set()


class PhoneText(BaseModel):
    text: str = ""


def _say(text: str, status: int = 200) -> PlainTextResponse:
    return PlainTextResponse(text, status_code=status)


async def _file(path: str) -> None:
    try:
        await file_note(path)
    except Exception:
        logger.warning("A phone note stays in the inbox for the sweep", exc_info=True)


@router.post("/note")
async def save_note(body: PhoneText, background: BackgroundTasks) -> PlainTextResponse:
    text = body.text.strip()
    if not text:
        return _say("Not saved: nothing was sent.", 400)
    if len(text) > NOTE_CHARS:
        return _say("Not saved: that is too long for one note.", 413)
    try:
        path = await client.capture(text, source="iphone")
    except NotesError as exc:
        logger.warning("A phone note was not saved: %s %s", exc.status, exc.detail)
        return _say("Not saved: your notes can't be reached right now.", 502)
    background.add_task(_file, path)
    return _say("Saved to your notes.")


@router.post("/ask")
async def ask(body: PhoneText) -> PlainTextResponse:
    question = body.text.strip()
    if not question:
        return _say("I didn't hear a question.", 400)
    turn = asyncio.create_task(run_turn(None, question, "voice", DEFAULT_TIMEZONE, device=DEVICE))
    _answering.add(turn)
    turn.add_done_callback(_answering.discard)
    done, _ = await asyncio.wait({turn}, timeout=ANSWER_SECONDS)
    if not done:
        return _say("I'm still working on that. The answer will be in Chat.", 202)
    try:
        _, answer = turn.result()
    except writer.ConversationBusy:
        return _say("I'm still busy with another reply. Try again in a moment.", 409)
    except Exception:
        logger.exception("A phone question failed")
        return _say("Something went wrong and I couldn't answer.", 500)
    return _say(answer or "I don't have an answer for that.")
