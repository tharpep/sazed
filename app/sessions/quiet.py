"""Alert once when a session working a card in progress goes quiet mid-turn."""

import logging
from datetime import UTC, datetime

from app.board import service as board
from app.config import settings
from app.notices import notify_simple
from app.sessions import service as sessions

logger = logging.getLogger(__name__)

_alerted: dict[str, datetime] = {}


async def alert_once() -> None:
    read = await board.read()
    doing = {c["id"]: c for c in read.cards if c["stage"] == "doing"}
    now = datetime.now(UTC)
    for s in read.sessions:
        card = doing.get(read.links[s["session_id"]]["card_id"])
        heard = s["last_heard_at"]
        if (
            card is None
            or s["state"] != "running"
            or s["ended_at"] is not None
            or sessions.open_question(s) is not None
            or (now - heard).total_seconds() <= settings.session_quiet_alert_s
            or _alerted.get(s["session_id"]) == heard
        ):
            continue
        _alerted[s["session_id"]] = heard
        hours = (now - heard).total_seconds() / 3600
        await notify_simple(
            "run_failed",
            f"Session {sessions.short_id(s['session_id'])} went quiet",
            f"{card['title']}: no word for {hours:.1f} h mid-turn.",
            {"card": card["id"].removeprefix("item:")},
        )
