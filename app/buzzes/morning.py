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

_task: asyncio.Task | None = None


async def send_waiting(at: datetime) -> None:
    """Once quiet is over, send what waited as one message; also drops month-old rows."""
    await store.prune(at - service.KEPT)
    if rule.is_quiet(at):
        return
    await store.hold_seen(rule.SEEN)
    rows = await store.waiting_to_send()
    if not rows:
        return
    first = rows[0]
    go = f"/api/buzzes/{first['id']}/go"
    if len(rows) == 1:
        title, body = first["title"], first["message"]
        refs = {k: v for k, v in json.loads(first["refs"]).items() if k != "url"}
        url = go if first["url"] else None
    else:
        title = f"{len(rows)} things from the night"
        body = "\n".join(row["title"] for row in rows)
        refs = {}
        url = f"{go}?all=1"
    if await notify_simple(first["kind"], title, body, refs, url=url, buzz_id=str(first["id"])):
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


async def _bills(today: date) -> list[Due]:
    """(kind, subject, title, message) for each bill due tomorrow."""
    tomorrow = (today + timedelta(days=1)).isoformat()
    return [
        (
            "bill",
            f"bill:{b['id']}:{tomorrow}",
            f"{b['name']} is due tomorrow",
            f"{'About ' if b['variable_amount'] else ''}${b['amount']:.2f}, due {tomorrow}.",
        )
        for b in await _read("/finance/upcoming")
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
    if at.hour < DATES_HOUR:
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
