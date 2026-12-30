"""Alert once when a session working a card in progress goes quiet mid-turn."""

from datetime import UTC, datetime
from typing import Any

from app.board import service as board
from app.config import settings
from app.notices import notify_simple
from app.sessions import service as sessions
from app.sessions import store as sessions_store

_alerted: dict[str, datetime] = {}


def _quiet(s: dict[str, Any], now: datetime) -> bool:
    return (
        s["state"] == "running"
        and s["ended_at"] is None
        and sessions.open_question(s) is None
        and (now - s["last_heard_at"]).total_seconds() > settings.session_quiet_alert_s
    )


async def alert_once() -> None:
    now = datetime.now(UTC)
    if not any(_quiet(s, now) for s in await sessions_store.recent(settings.session_live_hours)):
        return
    read = await board.read()
    live = {s["session_id"] for s in read.sessions}
    for session_id in _alerted.keys() - live:
        del _alerted[session_id]
    newest = sessions.sessions_by_card(read.sessions, read.links)
    for card in read.cards:
        s = newest.get(card["id"])
        if (
            card["stage"] != "doing"
            or s is None
            or not _quiet(s, now)
            or _alerted.get(s["session_id"]) == s["last_heard_at"]
        ):
            continue
        hours = (now - s["last_heard_at"]).total_seconds() / 3600
        if await notify_simple(
            "session_quiet",
            f"Session {sessions.short_id(s['session_id'])} went quiet",
            f"{card['title']}: no word for {hours:.1f} h mid-turn.",
            {"card": card["id"].removeprefix("item:")},
            subjects=[f"session:{s['session_id']}"],
        ):
            _alerted[s["session_id"]] = s["last_heard_at"]
