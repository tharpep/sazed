"""Device rules: tokens, who is online, the views, the socket's frames and sends to a device."""

import asyncio
import hashlib
import json
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlsplit

from app import notices
from app.devices import store

DEVICE_PING_S = 20
DEVICE_SILENT_S = 45
HELLO_TIMEOUT_S = 10
MAX_FRAME_BYTES = 16 * 1024
TEXT_MAX = 40
ACTIONS_MAX = 64
ACTION_MAX = 64
SESSIONS_MAX = 60
SESSION_ID_MAX = 64
SESSION_NAME_MAX = 200
WAITING_FOR_MAX = 60
STARTED_MS_MAX = 4_102_444_800_000

Kind = Literal["desktop", "laptop", "phone", "display", "console"]
STATES = frozenset({"active", "idle", "locked"})
SESSION_STATUSES = ("busy", "waiting", "idle")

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
    kept = [_storable(a) for a in actions if len(a) <= ACTION_MAX][:ACTIONS_MAX]
    return Hello(_storable(platform)[:TEXT_MAX], _storable(version)[:TEXT_MAX], kept)


def frame_state(frame: dict[str, Any]) -> str | None:
    state = frame.get("state")
    known = isinstance(state, str) and state in STATES
    return state if frame.get("type") == "state" and known else None


def _storable(value: str) -> str:
    """`value` without what Postgres text cannot hold: NUL and lone surrogates."""
    return value.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


def _words(value: Any, limit: int) -> str | None:
    return _storable(value).strip()[:limit] or None if isinstance(value, str) else None


def _started(value: Any) -> datetime | None:
    """The moment `value` names in epoch milliseconds, or None when it names none."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return datetime.fromtimestamp(value / 1000, UTC) if 0 <= value < STARTED_MS_MAX else None


def frame_sessions(frame: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The open sessions of a `sessions` frame, bad entries left out, or None when it is not one."""
    entries = frame.get("sessions")
    if frame.get("type") != "sessions" or not isinstance(entries, list):
        return None
    rows: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        session_id, status = entry.get("id"), entry.get("status")
        if not isinstance(session_id, str) or not 0 < len(session_id) <= SESSION_ID_MAX:
            continue
        if status not in SESSION_STATUSES or session_id != _storable(session_id):
            continue
        waiting_for = entry.get("waiting_for") if status == "waiting" else None
        rows.setdefault(
            session_id,
            {
                "id": session_id,
                "name": _words(entry.get("name"), SESSION_NAME_MAX),
                "status": status,
                "waiting_for": _words(waiting_for, WAITING_FOR_MAX),
                "started_at": _started(entry.get("started_at")),
            },
        )
    return list(rows.values())[:SESSIONS_MAX]


async def record(device_id: uuid.UUID, conn_id: uuid.UUID, frame: dict[str, Any]) -> bool:
    """Store what a frame says; False when a newer socket owns the device."""
    state = frame_state(frame)
    if state is not None:
        return await store.set_state(device_id, conn_id, state)
    if (rows := frame_sessions(frame)) is not None:
        return await store.set_open_sessions(device_id, conn_id, rows)
    if not await store.touch(device_id, conn_id):
        return False
    if (result := frame_result(frame)) is not None:
        await store.finish(device_id, conn_id, *result)
    return True


SendKind = Literal["link", "text", "notify"]
URL_MAX = 2048
SEND_TEXT_MAX = 4000
SEND_TITLE_MAX = 120
SOURCE_MAX = 40
ERROR_MAX = 200
RECEIVE_TTL_S = 24 * 3600
NOTIFY_TTL_S = 8
NOTIFY_WAIT_S = 10.0
NOTIFY_POLL_S = 0.5


class SendError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def url_problem(url: str, longest: int = URL_MAX) -> str | None:
    if len(url) > longest:
        return f"url is longer than {longest} characters"
    try:
        parts = urlsplit(url)
        hostname = parts.hostname
    except ValueError:
        return "url is not a valid url"
    if parts.scheme.lower() not in ("http", "https") or not hostname:
        return "url must be http or https with a host"
    return None


def send_problem(kind: Any, url: Any, text: Any, title: Any) -> str | None:
    """Why a send's fields do not fit its kind, or None when they do."""
    if kind not in ("link", "text", "notify"):
        return "kind must be link, text or notify"
    for field, value in (("url", url), ("text", text), ("title", title)):
        if value is not None and not isinstance(value, str):
            return f"{field} must be a string"
    if kind == "link" and not url:
        return "a link needs url"
    if kind == "link" and text:
        return "a link takes url, not text"
    if kind == "text" and not text:
        return "text needs text"
    if kind == "text" and url:
        return "text takes text, not url; send a link for a url"
    if kind == "notify" and not (title and text):
        return "notify needs title and text"
    if url and (problem := url_problem(url)):
        return problem
    if text and len(text) > SEND_TEXT_MAX:
        return f"text is longer than {SEND_TEXT_MAX} characters"
    if title and len(title) > SEND_TITLE_MAX:
        return f"title is longer than {SEND_TITLE_MAX} characters"
    return None


def command_for(
    kind: str, url: str | None, text: str | None, title: str | None
) -> tuple[str, dict[str, Any], int]:
    """(action, args, ttl seconds) for a checked send."""
    if kind == "notify":
        args: dict[str, Any] = {"title": title, "body": text} | ({"url": url} if url else {})
        return "notify", args, NOTIFY_TTL_S
    args = {"url": url} if kind == "link" else {"text": text}
    return "receive", args | ({"title": title} if title else {}), RECEIVE_TTL_S


def action_for(kind: str) -> str:
    return "notify" if kind == "notify" else "receive"


def phone_body(text: str | None, url: str | None) -> str:
    return "\n".join(part for part in (text, url) if part)


async def _reached_done(command_id: uuid.UUID) -> bool:
    clock = asyncio.get_running_loop()
    deadline = clock.time() + NOTIFY_WAIT_S
    while True:
        status = await store.command_status(command_id)
        if status == "done":
            return True
        if status == "failed" or clock.time() >= deadline:
            return False
        await asyncio.sleep(NOTIFY_POLL_S)


async def send(
    device_id: uuid.UUID,
    kind: str,
    url: str | None = None,
    text: str | None = None,
    title: str | None = None,
    source: str = "api",
) -> dict[str, Any]:
    """Queue a link, text or notification for a device; a notify falls back to the phone."""
    if problem := send_problem(kind, url, text, title):
        raise SendError(422, problem)
    device = await store.get(device_id)
    if device is None:
        raise SendError(404, "Device not found")
    if device["approved_at"] is None:
        raise SendError(409, "Device is not approved")
    action, args, ttl_s = command_for(kind, url, text, title)
    if action not in device["actions"]:
        raise SendError(409, f"Device does not take {action}")
    online = is_online(device, device["db_now"])
    straight_to_phone = action == "notify" and not online
    row = await store.insert_command(
        device_id, action, args, source[:SOURCE_MAX], ttl_s, to_phone=straight_to_phone
    )
    out = {"id": str(row["id"]), "status": row["status"], "device_online": online}
    if action != "notify":
        return out
    if not straight_to_phone:
        if await _reached_done(row["id"]) or not await store.expire_for_fallback(row["id"]):
            return out | {"status": "done", "delivered": "device"}
    pushed = await notices.notify_simple("asked", title or "", phone_body(text, url), url=url)
    return out | {"status": "expired", "delivered": "phone" if pushed else "none"}


def frame_result(frame: dict[str, Any]) -> tuple[uuid.UUID, bool, str | None] | None:
    """(command id, ok, error) from a `result` frame, or None when it is not one."""
    if frame.get("type") != "result" or not isinstance(frame.get("ok"), bool):
        return None
    try:
        command_id = uuid.UUID(str(frame.get("id")))
    except ValueError:
        return None
    error = frame.get("error")
    error = _storable(error)[:ERROR_MAX] if isinstance(error, str) else None
    return command_id, frame["ok"], error


def invoke_frame(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "invoke",
        "id": str(row["id"]),
        "action": row["action"],
        "args": row["args"],
        "expires_at": row["expires_at"].isoformat(),
    }


def match_device(rows: list[dict[str, Any]], wanted: str) -> dict[str, Any] | None:
    """The device whose id or name (any case) is `wanted`."""
    key = wanted.strip().casefold()
    return next((r for r in rows if str(r["id"]) == key or r["name"].casefold() == key), None)


def current_device(rows: list[dict[str, Any]], action: str) -> dict[str, Any] | None:
    """The online device taking `action` Pryce is most likely at: active, then latest heard."""
    online = [r for r in rows if is_online(r, r["db_now"]) and action in r["actions"]]
    return max(online, key=lambda r: (r["state"] == "active", r["last_seen_at"]), default=None)
