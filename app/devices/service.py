"""Device rules: tokens, who is online, the views, and the socket's frame decisions."""

import hashlib
import json
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from app.devices import store

DEVICE_PING_S = 20
DEVICE_SILENT_S = 45
HELLO_TIMEOUT_S = 10
MAX_FRAME_BYTES = 16 * 1024
TEXT_MAX = 40
ACTIONS_MAX = 64
ACTION_MAX = 64

Kind = Literal["desktop", "laptop", "phone", "display", "console"]
STATES = frozenset({"active", "idle", "locked"})

CLOSE_UNSUPPORTED = 1003
CLOSE_TOO_BIG = 1009
CLOSE_BAD_HELLO = 4400
CLOSE_UNAPPROVED = 4403
CLOSE_SILENT = 4408
CLOSE_SUPERSEDED = 4409


class Close(Exception):
    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Hello:
    platform: str
    version: str
    actions: list[str]


def new_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def bearer_token(header: str | None) -> str | None:
    scheme, _, token = (header or "").partition(" ")
    token = token.strip()
    return token if scheme.lower() == "bearer" and token else None


def is_online(row: dict[str, Any], now: datetime) -> bool:
    return (
        row["approved_at"] is not None
        and row["conn_id"] is not None
        and row["last_seen_at"] is not None
        and now - row["last_seen_at"] <= timedelta(seconds=DEVICE_SILENT_S)
    )


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def view(row: dict[str, Any]) -> dict[str, Any]:
    online = is_online(row, row["db_now"])
    return {
        "id": str(row["id"]),
        "name": row["name"],
        "kind": row["kind"],
        "platform": row["platform"],
        "version": row["version"],
        "actions": row["actions"],
        "approved": row["approved_at"] is not None,
        "online": online,
        "state": row["state"] if online else None,
        "last_seen_at": _iso(row["last_seen_at"]),
        "connected_at": _iso(row["connected_at"]),
        "created_at": _iso(row["created_at"]),
    }


def tool_view(row: dict[str, Any]) -> dict[str, Any]:
    full = view(row)
    return {k: v for k, v in full.items() if k not in ("actions", "connected_at", "created_at")}


async def register(name: str, kind: str, platform: str) -> dict[str, str]:
    token = new_token()
    device_id = await store.insert(name, kind, platform, hash_token(token))
    return {"id": str(device_id), "token": token}


async def list_devices() -> list[dict[str, Any]]:
    return [view(r) for r in await store.list_all()]


async def approve(device_id: uuid.UUID) -> dict[str, Any] | None:
    row = await store.approve(device_id)
    return view(row) if row else None


def read_frame(message: dict[str, Any]) -> dict[str, Any]:
    """One received socket message as a JSON object; raises Close for anything else."""
    text = message.get("text")
    if text is None:
        raise Close(CLOSE_UNSUPPORTED)
    if len(text.encode()) > MAX_FRAME_BYTES:
        raise Close(CLOSE_TOO_BIG)
    try:
        frame = json.loads(text)
    except ValueError:
        raise Close(CLOSE_UNSUPPORTED) from None
    if not isinstance(frame, dict):
        raise Close(CLOSE_UNSUPPORTED)
    return frame


def parse_hello(frame: dict[str, Any]) -> Hello | None:
    platform, version, actions = frame.get("platform"), frame.get("version"), frame.get("actions")
    if frame.get("type") != "hello" or not isinstance(platform, str):
        return None
    if not isinstance(version, str) or not isinstance(actions, list):
        return None
    if not all(isinstance(a, str) for a in actions):
        return None
    kept = [a for a in actions if len(a) <= ACTION_MAX][:ACTIONS_MAX]
    return Hello(platform[:TEXT_MAX], version[:TEXT_MAX], kept)


def frame_state(frame: dict[str, Any]) -> str | None:
    state = frame.get("state")
    return state if frame.get("type") == "state" and state in STATES else None


async def record(device_id: uuid.UUID, conn_id: uuid.UUID, frame: dict[str, Any]) -> bool:
    """Store what a frame says; False when a newer socket owns the device."""
    state = frame_state(frame)
    if state is not None:
        return await store.set_state(device_id, conn_id, state)
    return await store.touch(device_id, conn_id)
