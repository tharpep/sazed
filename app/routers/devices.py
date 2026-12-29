"""Devices: the registry, and what a device does with its own token: its socket and its notes."""

import asyncio
import logging
import uuid
from typing import Any, Self

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from pydantic import BaseModel, Field, model_validator

from app.devices import live, service, store
from app.notes import client as notes
from app.notes.saved import file_then_look, first_saved

router = APIRouter()
token_router = APIRouter()
logger = logging.getLogger(__name__)

NOTE_SOURCE = "pc"
NOTE_URL_MAX = 8000
NOTE_PICTURE_MAX = 7_000_000
NOTES_REFUSED = frozenset({400, 409, 413, 422})
# Any of these ends the link where the notes service reads one, so the rest could be a second link.
LINK_ENDS = ("<", ">", '"', "`", "![", "](")


class RegisterIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    kind: service.Kind
    platform: str = Field("", max_length=service.TEXT_MAX)


@router.post("/register", status_code=201)
async def register(body: RegisterIn) -> dict[str, str]:
    return await service.register(body.name, body.kind, body.platform)


@router.get("")
async def list_devices() -> dict[str, Any]:
    return {"devices": await service.list_devices()}


@router.post("/{device_id}/approve")
async def approve(device_id: uuid.UUID) -> dict[str, Any]:
    found = await service.approve(device_id)
    if found is None:
        raise HTTPException(404, "Device not found")
    return found


class SendIn(BaseModel):
    kind: service.SendKind
    url: str | None = Field(None, max_length=service.URL_MAX)
    text: str | None = Field(None, max_length=service.SEND_TEXT_MAX)
    title: str | None = Field(None, max_length=service.SEND_TITLE_MAX)
    source: str = Field("api", min_length=1, max_length=service.SOURCE_MAX)


@router.post("/{device_id}/send")
async def send(device_id: uuid.UUID, body: SendIn) -> dict[str, Any]:
    try:
        return await service.send(
            device_id, body.kind, body.url, body.text, body.title, body.source
        )
    except service.SendError as e:
        raise HTTPException(e.status, e.detail) from None


async def approved_device(request: Request) -> dict[str, Any]:
    token = service.bearer_token(request.headers.get("authorization"))
    device = await store.by_token_hash(service.hash_token(token)) if token else None
    if device is None:
        raise HTTPException(401, "Unknown device")
    if device["approved_at"] is None:
        raise HTTPException(403, "Device is not approved")
    return device


class NoteIn(BaseModel):
    capture_id: uuid.UUID
    url: str | None = None
    picture: str | None = Field(None, min_length=1, max_length=NOTE_PICTURE_MAX)

    @model_validator(mode="after")
    def _one_thing(self) -> Self:
        if (self.url is None) == (self.picture is None):
            raise ValueError("send url or picture, one of them")
        if self.url is not None:
            if any(c.isspace() for c in self.url) or any(end in self.url for end in LINK_ENDS):
                raise ValueError("url is not one link")
            if problem := service.url_problem(self.url, NOTE_URL_MAX):
                raise ValueError(problem)
        return self


class NoteOut(BaseModel):
    path: str
    first_saved: str | None = None


@token_router.post("/note", status_code=201, dependencies=[Depends(approved_device)])
async def save_note(body: NoteIn, background: BackgroundTasks) -> NoteOut:
    """Add a link or a picture to Notes; a 5xx is worth sending again with the same capture_id."""
    capture_id = str(body.capture_id)
    try:
        content = body.url or f"![](/{await notes.attach(body.picture or '', capture_id)})"
        saved = await notes.capture(content, source=NOTE_SOURCE, capture_id=capture_id)
    except notes.NotesError as exc:
        logger.warning("A device's note was not saved: %s %s", exc.status, exc.detail)
        if exc.status in NOTES_REFUSED:
            raise HTTPException(422, "Notes refused it") from exc
        raise HTTPException(503, "Notes could not be reached") from exc
    if saved.get("repeat"):
        return NoteOut(path=saved["path"], first_saved=first_saved(saved))
    background.add_task(file_then_look, saved["path"])
    return NoteOut(path=saved["path"])


async def _receive(websocket: WebSocket, timeout: float) -> dict[str, Any] | None:
    try:
        message = await asyncio.wait_for(websocket.receive(), timeout)
    except TimeoutError:
        return None
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(message.get("code", 1000))
    return service.read_frame(message)


async def _deliver(websocket: WebSocket, device_id: uuid.UUID, conn_id: uuid.UUID) -> None:
    for row in await store.claim(device_id, conn_id):
        await websocket.send_json(service.invoke_frame(row))


async def _serve(websocket: WebSocket, device_id: uuid.UUID, conn_id: uuid.UUID) -> None:
    first = await _receive(websocket, service.HELLO_TIMEOUT_S)
    hello = service.parse_hello(first) if first is not None else None
    if hello is None:
        raise service.Close(service.CLOSE_BAD_HELLO)
    await store.hello(device_id, conn_id, hello.platform, hello.version, hello.actions)
    await store.requeue_receives(device_id, conn_id)
    wake = live.register(device_id, conn_id)
    try:
        await websocket.send_json({"type": "welcome", "device_id": str(device_id)})
        await _deliver(websocket, device_id, conn_id)
        await _loop(websocket, device_id, conn_id, wake)
    finally:
        live.unregister(device_id, conn_id)


async def _loop(
    websocket: WebSocket, device_id: uuid.UUID, conn_id: uuid.UUID, wake: asyncio.Event
) -> None:
    clock = asyncio.get_running_loop()
    heard = clock.time()
    next_ping = heard + service.DEVICE_PING_S
    receiving: asyncio.Future | None = None
    waking: asyncio.Future | None = None
    try:
        while True:
            now = clock.time()
            if now - heard >= service.DEVICE_SILENT_S:
                raise service.Close(service.CLOSE_SILENT)
            if now >= next_ping:
                await websocket.send_json({"type": "ping"})
                next_ping = now + service.DEVICE_PING_S
                await _deliver(websocket, device_id, conn_id)
                continue
            receiving = receiving or asyncio.ensure_future(websocket.receive())
            waking = waking or asyncio.ensure_future(wake.wait())
            done, _ = await asyncio.wait(
                {receiving, waking},
                timeout=min(next_ping, heard + service.DEVICE_SILENT_S) - now,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if waking in done:
                waking = None
                wake.clear()
                await _deliver(websocket, device_id, conn_id)
            if receiving in done:
                message = receiving.result()
                receiving = None
                if message["type"] == "websocket.disconnect":
                    raise WebSocketDisconnect(message.get("code", 1000))
                frame = service.read_frame(message)
                heard = clock.time()
                if not await service.record(device_id, conn_id, frame):
                    raise service.Close(service.CLOSE_SUPERSEDED)
    finally:
        pending = [f for f in (receiving, waking) if f is not None]
        for future in pending:
            future.cancel()
        if pending:
            await asyncio.wait(pending)
        for future in pending:
            if not future.cancelled():
                future.exception()


@token_router.websocket("/socket")
async def device_socket(websocket: WebSocket) -> None:
    token = service.bearer_token(websocket.headers.get("authorization"))
    device = await store.by_token_hash(service.hash_token(token)) if token else None
    if device is None:
        await websocket.close()
        return
    await websocket.accept()
    if device["approved_at"] is None:
        await websocket.close(code=service.CLOSE_UNAPPROVED)
        return
    conn_id = uuid.uuid4()
    try:
        await _serve(websocket, device["id"], conn_id)
    except service.Close as e:
        await websocket.close(code=e.code)
    except WebSocketDisconnect:
        pass
    finally:
        await store.release(device["id"], conn_id)
