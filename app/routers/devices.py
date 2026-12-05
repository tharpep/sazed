"""Devices: the registry over REST and the presence socket each device dials out on."""

import asyncio
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from app.devices import service, store

router = APIRouter()
socket_router = APIRouter()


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


async def _receive(websocket: WebSocket, timeout: float) -> dict[str, Any] | None:
    try:
        message = await asyncio.wait_for(websocket.receive(), timeout)
    except TimeoutError:
        return None
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(message.get("code", 1000))
    return service.read_frame(message)


async def _serve(websocket: WebSocket, device_id: uuid.UUID, conn_id: uuid.UUID) -> None:
    first = await _receive(websocket, service.HELLO_TIMEOUT_S)
    hello = service.parse_hello(first) if first is not None else None
    if hello is None:
        raise service.Close(service.CLOSE_BAD_HELLO)
    await store.hello(device_id, conn_id, hello.platform, hello.version, hello.actions)
    await websocket.send_json({"type": "welcome", "device_id": str(device_id)})
    clock = asyncio.get_running_loop()
    heard = clock.time()
    next_ping = heard + service.DEVICE_PING_S
    while True:
        now = clock.time()
        if now - heard >= service.DEVICE_SILENT_S:
            raise service.Close(service.CLOSE_SILENT)
        if now >= next_ping:
            await websocket.send_json({"type": "ping"})
            next_ping = now + service.DEVICE_PING_S
            continue
        frame = await _receive(websocket, min(next_ping, heard + service.DEVICE_SILENT_S) - now)
        if frame is None:
            continue
        heard = clock.time()
        if not await service.record(device_id, conn_id, frame):
            raise service.Close(service.CLOSE_SUPERSEDED)


@socket_router.websocket("/socket")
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
