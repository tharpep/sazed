"""The 07:00 send of what waited and the 09:00 bills and tasks, looked at every minute."""

import asyncio
import json
import logging
from datetime import date, datetime, timedelta
from typing import Any

from app.buzzes import rule, service, store
from app.config import settings
from app.http_client import get_client
from app.notices import NoticeKind, notify_simple

logger = logging.getLogger(__name__)

CHECK_SECONDS = 60
DATES_HOUR = 9
MESSAGE_MAX = 300

_task: asyncio.Task | None = None


def _listed(titles: list[str], room: int) -> str:
    """The titles one to a line, ending in how many more there are when they don't fit."""
    for shown in range(len(titles), 0, -1):
        more = [f"and {len(titles) - shown} more"] if shown < len(titles) else []
        text = "\n".join([*titles[:shown], *more])
        if len(text) <= room:
            return text
    return f"{len(titles)} things"


async def send_waiting(at: datetime) -> None:
    """Send what waited as one message once it may buzz; also drops month-old rows."""
    await store.prune(at - service.KEPT)
    rows = await service.to_send(at)
    if not rows:
        return
    names = await service.about_to_mute({row["kind"] for row in rows})
    warning = f"\nLeave this alone too and these go quiet: {', '.join(names)}." if names else ""
    room = MESSAGE_MAX - len(warning)
    first = rows[0]
    kind = first["kind"]
    go = f"/api/buzzes/{first['id']}/go"
    if len(rows) == 1:
        title, body = first["title"], first["message"]
        if len(body) > room:
            body = f"{body[: room - 1]}…"
        refs = {k: v for k, v in json.loads(first["refs"]).items() if k != "url"}
        url = go if first["url"] else None
    else:
        kind = "service_down" if {row["kind"] for row in rows} == {"service_down"} else "asked"
        title = f"{len(rows)} things that waited"
        if at.hour == rule.QUIET_UNTIL:
            title = f"{len(rows)} things from the night"
        body = _listed([row["title"] for row in rows], room)
        refs = {}
        url = f"{go}?all=1"
    body += warning
    if await notify_simple(kind, title, body, refs, url=url, buzz_id=str(first["id"])):
        await service.sent(rows)


async def _read(path: str) -> Any:
    resp = await get_client().get(
        f"{settings.gateway_url}{path}",
        headers={"X-API-Key": settings.gateway_api_key},
        timeout=30.0,
    )
    resp.raise_for_status()
    return resp.json()


Due = tuple[NoticeKind, str, str, str]


def _amount(bill: dict[str, Any]) -> str:
    if bill["amount"] is None:
        return ""
    return f"{'About ' if bill['variable_amount'] else ''}${bill['amount']:.2f}. "


async def _bills(today: date) -> list[Due]:
    """(kind, subject, title, message) for each bill due tomorrow."""
    tomorrow = (today + timedelta(days=1)).isoformat()
    return [
        (
            "bill",
            f"bill:{b['id']}:{tomorrow}",
            f"{b['name']} is due tomorrow",
            f"{_amount(b)}Due {tomorrow}.",
        )
        for b in await _read("/finance/upcoming?unpriced=true")
        if b["due_date"] == tomorrow
    ]


async def _tasks(today: date) -> list[Due]:
    """(kind, subject, title, message) for each open task due today."""
    day = today.isoformat()
    due: list[Due] = []
    for listed in (await _read("/tasks/lists"))["lists"]:
        for task in (await _read(f"/tasks/lists/{listed['id']}/tasks"))["tasks"]:
            if (task.get("due") or "")[:10] == day:
                title = f"Due today: {task['title']}"
                body = task.get("notes") or f"On the list {listed['title']}."
                due.append(("task", f"task:{task['id']}:{day}", title, body))
    return due


async def _send_date(kind: NoticeKind, subject: str, title: str, body: str) -> bool:
    """Send one date unless it has a row, and record it if it went unasked; False to retry."""
    if await store.has_subject(subject):
        return True
    if not await notify_simple(kind, title, body, subjects=[subject]):
        return False
    if not await store.has_subject(subject):
        await service.decide(kind, rule.Notice([subject], None, title, body, {}, None))
    return True


async def send_dates(at: datetime) -> bool:
    """From 09:00, send tomorrow's bills and today's tasks; True when the day needs no more."""
    if at.hour < DATES_HOUR or rule.is_quiet(at):
        return False
    done = True
    for source in (_bills, _tasks):
        try:
            found = await source(at.date())
        except Exception:
            logger.warning("Could not read what is due (%s)", source.__name__, exc_info=True)
            done = False
            continue
        for due in found:
            done = await _send_date(*due) and done
    return done


async def _loop() -> None:
    dated: date | None = None
    while True:
        at = service.now()
        try:
            await send_waiting(at)
        except Exception:
            logger.exception("Sending what waited failed")
        if dated != at.date():
            try:
                if await send_dates(at):
                    dated = at.date()
            except Exception:
                logger.exception("Sending the day's dates failed")
        await asyncio.sleep(CHECK_SECONDS)


async def start() -> None:
    global _task
    if not (settings.worker_key and settings.database_url and settings.gateway_url):
        logger.info("Morning buzzes disabled (not the homelab)")
        return
    _task = asyncio.create_task(_loop())
    logger.info("Morning buzzes started (every %ss)", CHECK_SECONDS)


async def stop() -> None:
    if _task is not None:
        _task.cancel()
        await asyncio.gather(_task, return_exceptions=True)
