"""Chat endpoint — main agent interface."""

import logging
import uuid

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.agent import conversation, writer
from app.agent.loop import edit_cutoff, run_turn, run_turn_stream

router = APIRouter()
logger = logging.getLogger(__name__)

_BUSY = "Another reply is still running in this conversation. Try again in a moment."

_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


class UserLocation(BaseModel):
    latitude: float
    longitude: float
    accuracy: float | None = None


class ChatRequest(BaseModel):
    session_id: str | None = None
    message: str
    mode: str = "chat"
    timezone: str | None = None
    location: UserLocation | None = None
    session_type: str = "chat"
    screen: list[str] | None = None
    # A newer message from the same device cancels that device's running turn; without one the
    # request waits behind any running turn (app/agent/writer.py).
    device: str | None = Field(None, min_length=1, max_length=100)


class ChatResponse(BaseModel):
    session_id: str
    response: str


@router.post("", response_model=ChatResponse)
async def chat(body: ChatRequest):
    if not body.message.strip():
        raise HTTPException(400, "Message cannot be empty")

    logger.debug(f"POST /chat: session={body.session_id}, message='{body.message[:120]}'")
    try:
        session_id, response_text = await run_turn(
            body.session_id,
            body.message,
            body.mode,
            body.timezone,
            body.location,
            session_type=body.session_type,
            screen=body.screen,
            device=body.device,
        )
    except writer.ConversationBusy:
        raise HTTPException(409, _BUSY)
    logger.debug(f"POST /chat: done, session={session_id}, response='{response_text[:120]}'")
    return ChatResponse(session_id=session_id, response=response_text)


@router.post("/stream")
async def chat_stream(body: ChatRequest, request: Request):
    if not body.message.strip():
        raise HTTPException(400, "Message cannot be empty")

    logger.debug(f"POST /chat/stream: session={body.session_id}, message='{body.message[:120]}'")
    return StreamingResponse(
        run_turn_stream(
            body.session_id,
            body.message,
            body.mode,
            body.timezone,
            body.location,
            session_type=body.session_type,
            screen=body.screen,
            request=request,
            device=body.device,
        ),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


class EditMessageRequest(BaseModel):
    session_id: str
    message_index: int
    message: str
    mode: str = "chat"
    timezone: str | None = None
    location: UserLocation | None = None
    session_type: str = "chat"
    device: str | None = Field(None, min_length=1, max_length=100)


async def _check_edit(body: EditMessageRequest) -> None:
    if not body.message.strip():
        raise HTTPException(400, "Message cannot be empty")
    try:
        if await conversation.runs_in_main(body.session_id, body.session_type):
            await conversation.check_editable(uuid.UUID(body.session_id))
        await edit_cutoff(body.session_id, body.message_index)
    except conversation.StretchClosed as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(404, str(e))


@router.post("/edit", response_model=ChatResponse)
async def edit_message(body: EditMessageRequest):
    """Replace a past user message and everything after it, then re-run the turn.

    message_index is 0-based, counting only real user-authored text messages in the
    session (see truncate_session_from_user_message for the exact rule). The truncation runs
    under the conversation's writer lease, with the turn.
    """
    await _check_edit(body)
    try:
        session_id, response_text = await run_turn(
            body.session_id,
            body.message,
            body.mode,
            body.timezone,
            body.location,
            session_type=body.session_type,
            device=body.device,
            edit_index=body.message_index,
        )
    except writer.ConversationBusy:
        raise HTTPException(409, _BUSY)
    except conversation.StretchClosed as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(404, str(e))
    return ChatResponse(session_id=session_id, response=response_text)


@router.post("/edit/stream")
async def edit_message_stream(body: EditMessageRequest, request: Request):
    """Streaming variant of POST /chat/edit."""
    await _check_edit(body)
    return StreamingResponse(
        run_turn_stream(
            body.session_id,
            body.message,
            body.mode,
            body.timezone,
            body.location,
            session_type=body.session_type,
            request=request,
            device=body.device,
            edit_index=body.message_index,
        ),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )
