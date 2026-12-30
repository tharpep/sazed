"""What the buzz routes and the morning loop do; each decision or change of a kind is locked."""

import json
import logging
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from itertools import takewhile
from typing import Any
from urllib.parse import urlsplit

from asyncpg import Connection, Record

from app.buzzes import kinds, rule, store
from app.buzzes.kinds import KINDS, KindState

logger = logging.getLogger(__name__)

LISTED = timedelta(days=7)
FOLDED = timedelta(days=7)
KEPT = timedelta(days=30)
WONT = "This one won't buzz."
WONT_AT_SEVEN = "This one won't buzz at 07:00."
MORNING_PAGE = "/?page=system.buzzes"
_OPENS = (
    ("card", "backlog"),
    ("job", "job"),
    ("automation", "automation"),
    ("dispatch", "dispatch"),
    ("service", "service"),
)


class Unknown(Exception):
    """No such buzz."""


class Refused(Exception):
    """This buzz can't be corrected or undone, or is no longer what the page showed."""


def now() -> datetime:
    return datetime.now(rule.LOCAL)


def _local(at: datetime) -> datetime:
    return at.astimezone(rule.LOCAL)


def _web(url: str | None) -> str | None:
    """The url when it is an http(s) address, else None."""
    try:
        parts = urlsplit(url or "")
    except ValueError:
        return None
    return url if parts.scheme in ("http", "https") and parts.netloc else None


def _state(kind_id: str, changed: Mapping[str, Record]) -> KindState:
    row = changed.get(kind_id)
    if row is None:
        return KINDS[kind_id]
    return replace(
        KINDS[kind_id],
        on=row["on"],
        repeats=row["repeats"],
        at_night=row["at_night"],
        muted_at=row["muted_at"],
    )


async def _set_kind(conn: Connection, kind: KindState, at: datetime) -> None:
    await store.save_kind(conn, kind, at)
    await store.drop_corrections(conn, kind.id)


async def _left_alone(
    conn: Connection, kind_id: str, changed: dict[str, Record], at: datetime
) -> int:
    """How many times in a row this kind buzzed and nothing was done about it."""
    changed_at = changed[kind_id]["changed_at"] if kind_id in changed else None
    buzzed = await store.newest_buzzed(conn, kind_id, changed_at, at - rule.LOOKED)
    alone = takewhile(lambda r: not r["dealt_with"], buzzed)
    return rule.times_left_alone([r["buzzed_at"] for r in alone])


async def decide(
    kind_id: str, notice: rule.Notice, new_id: uuid.UUID | None = None
) -> dict[str, Any]:
    """Apply the rule to one message and record the answer."""
    if kind_id not in KINDS:
        logger.info("Unknown buzz kind %r, taken as asked", kind_id)
        kind_id = "asked"
    async with store.locked(kind_id) as conn:
        at = now()
        changed = await store.changed_kinds(conn)
        kind = _state(kind_id, changed)
        row = await store.last_incident(conn, kind_id, notice.subjects)
        last = rule.Incident(**dict(row)) if row else None
        left_alone = await _left_alone(conn, kind_id, changed, at)
        verdict = rule.decide(kind, notice, last, left_alone, _local(at))
        if verdict.mute:
            await _set_kind(conn, replace(kind, on=False, muted_at=at), at)
        buzz_id = None
        if verdict.state == "held":
            buzz_id = await store.fold_held(
                conn,
                kind_id,
                notice.subjects,
                verdict.why,
                notice.title,
                notice.message,
                notice.refs,
                _web(notice.url),
                at,
                at - FOLDED,
            )
        if buzz_id is None:
            buzz_id = new_id or uuid.uuid4()
            await store.insert(
                conn,
                buzz_id,
                at,
                kind_id,
                notice.subjects,
                notice.level,
                notice.title,
                notice.message,
                notice.refs,
                _web(notice.url),
                verdict.state,
                verdict.why,
            )
    return {"id": str(buzz_id), "state": verdict.state, "warn": verdict.warn}


async def clear(kind_ids: list[str], subject: str) -> int:
    """The thing is fixed: how many incidents have nothing left open."""
    async with store.locked(*kind_ids) as conn:
        return await store.clear(conn, kind_ids, subject, now(), rule.FIXED)


async def cleared(kind_ids: list[str], subject: str) -> None:
    """`clear` from inside Sazed: a failure is logged and never fails the caller's own work."""
    try:
        await clear(kind_ids, subject)
    except Exception:
        logger.warning("Could not clear %s of %s", kind_ids, subject, exc_info=True)


@asynccontextmanager
async def _one(buzz_id: uuid.UUID) -> AsyncIterator[tuple[Connection, Record]]:
    """One row, read again under its kind's lock."""
    found = await store.find(buzz_id)
    if found is None:
        raise Unknown
    async with store.locked(found["kind"]) as conn:
        row = await store.find(buzz_id, conn)
        if row is None:
            raise Unknown
        yield conn, row


async def unsent(buzz_id: uuid.UUID) -> bool:
    """Keep a buzz the gateway could not send, to send it from here; False if it won't be sent."""
    async with _one(buzz_id) as (conn, row):
        if row["state"] == "buzzed" and row["opened_at"] is None:
            if row["cleared_at"] is not None:
                await store.take_back(conn, buzz_id, "held", rule.FIXED)
                return False
            await store.take_back(conn, buzz_id, "waiting", rule.UNREACHED)
            return True
        return row["state"] == "waiting"


async def opened(buzz_id: uuid.UUID) -> None:
    """Mark it opened from the page."""
    if await store.find(buzz_id) is None:
        raise Unknown
    await store.mark_opened(buzz_id, now())


async def go(buzz_id: uuid.UUID, whole_message: bool) -> str:
    """Mark it opened by its button and say where that leads."""
    row = await store.find(buzz_id)
    if row is None or not (whole_message or row["url"]):
        raise Unknown
    if whole_message:
        await store.mark_message_opened(buzz_id, row["buzzed_at"], now())
        return MORNING_PAGE
    await store.mark_opened(buzz_id, now())
    return row["url"]


def _can_correct(row: Record, at: datetime) -> bool:
    if row["state"] == "waiting":
        return row["seen_at"] is None or _local(at) < rule.quiet_ends(_local(row["at"]))
    return row["why"] not in (rule.SEEN, rule.FIXED)


def _view(row: Record, kind: KindState, at: datetime) -> dict[str, Any]:
    refs = json.loads(row["refs"])
    opens = next((f"{screen}:{refs[ref]}" for ref, screen in _OPENS if refs.get(ref)), None)
    correction = json.loads(row["correction"]) if row["correction"] else None
    off = row["state"] == "waiting" and not kind.on
    return {
        "id": str(row["id"]),
        "at": _local(row["buzzed_at"] or row["last_at"]),
        "title": row["title"],
        "why": rule.held_off(kind) if off else row["why"],
        "kind": row["kind"],
        "times": row["times"],
        "state": "held" if off else row["state"],
        "open": opens,
        "url": f"/api/buzzes/{row['id']}/go" if row["url"] else None,
        "message": row["message"],
        "corrected": correction["sentence"] if correction else None,
        "can_correct": not off and _can_correct(row, at),
    }


async def week() -> dict[str, Any]:
    at = now()
    changed = await store.changed_kinds()
    rows = await store.since(at - LISTED)
    views = [_view(row, _state(row["kind"], changed), at) for row in rows]
    views.sort(key=lambda v: v["at"], reverse=True)
    lists = {s: [v for v in views if v["state"] == s] for s in ("waiting", "buzzed", "held")}
    lists["held"].sort(key=lambda v: _state(v["kind"], changed).group != "broke")
    states = [_state(kind_id, changed) for kind_id in KINDS]
    return {
        "quiet_until": "07:00" if rule.is_quiet(_local(at)) else None,
        **lists,
        "kinds": [
            {
                "id": k.id,
                "name": k.name,
                "group": k.group,
                "on": k.on,
                "when": kinds.when(k),
                "muted_at": k.muted_at,
                "repeats": k.repeats,
                "at_night": k.at_night,
                "can_mute": k.can_mute,
            }
            for k in states
        ],
    }


async def change_kind(kind_id: str, changes: dict[str, Any]) -> None:
    """Apply the owner's settings; muting turns the kind off, any other change ends a mute."""
    if not changes:
        return
    async with store.locked(kind_id) as conn:
        at = now()
        changes = dict(changes)
        muted = changes.pop("muted", False)
        kind = replace(_state(kind_id, await store.changed_kinds(conn)), **changes, muted_at=None)
        if muted:
            kind = replace(kind, on=False, muted_at=at)
        await _set_kind(conn, kind, at)


async def correct(buzz_id: uuid.UUID, shown: str | None) -> None:
    """Keep a waiting one from buzzing, hold a buzzed one's kind back, or let a held one's buzz."""
    async with _one(buzz_id) as (conn, row):
        at = now()
        if row["correction"] or not _can_correct(row, at) or shown not in (None, row["state"]):
            raise Refused
        if row["state"] == "waiting":
            sentence = WONT_AT_SEVEN if rule.is_quiet(_local(at)) else WONT
            await store.mark_seen(conn, buzz_id, at, {"sentence": sentence, "waiting": True})
            return
        kind = _state(row["kind"], await store.changed_kinds(conn))
        before = {
            "on": kind.on,
            "repeats": kind.repeats,
            "at_night": kind.at_night,
            "muted_at": kind.muted_at.isoformat() if kind.muted_at else None,
        }
        if row["state"] == "buzzed":
            new = replace(kind, on=False, muted_at=None)
            sentence = f'"{kind.name}" is now held back.'
            if kind.group != "never":
                sentence += " Your phone won't tell you about these."
        else:
            daily = kind.repeats is not None and rule.held_as_repeat(row["why"])
            new = replace(kind, on=True, muted_at=None, repeats="daily" if daily else kind.repeats)
            words = kinds.when(new)
            sentence = f'"{kind.name}" now buzzes {words[0].lower()}{words[1:]}.'
        await _set_kind(conn, new, at)
        await store.stamp(conn, kind.id, row["state"], {"sentence": sentence, "before": before})


async def undo(buzz_id: uuid.UUID) -> None:
    """Take a correction back: the waiting mark, or the kind's earlier settings."""
    async with _one(buzz_id) as (conn, row):
        at = now()
        if not row["correction"] or not _can_correct(row, at):
            raise Refused
        correction = json.loads(row["correction"])
        if "waiting" in correction:
            if row["state"] != "waiting":
                raise Refused
            await store.mark_seen(conn, buzz_id, None, None)
            return
        before = correction["before"]
        muted_at = before["muted_at"] and datetime.fromisoformat(before["muted_at"])
        kind = replace(KINDS[row["kind"]], **{**before, "muted_at": muted_at})
        await _set_kind(conn, kind, at)


async def to_send(at: datetime) -> list[Record]:
    """What may go out now, what broke first; once quiet ends, holds what was seen or turned off."""
    changed = await store.changed_kinds()
    if rule.is_quiet(at):
        rows = await store.waiting_to_send()
        return [r for r in rows if (k := _state(r["kind"], changed)).on and k.at_night]
    await store.hold_seen(rule.SEEN)
    for kind in (_state(kind_id, changed) for kind_id in changed):
        if not kind.on:
            await store.hold_waiting(kind.id, rule.held_off(kind))
    rows = await store.waiting_to_send()
    return sorted(rows, key=lambda r: KINDS[r["kind"]].group != "broke")


async def about_to_mute(kind_ids: set[str]) -> list[str]:
    """The names of these kinds that go quiet if what is about to be sent is left alone too."""
    at = now()
    names = []
    for kind_id in sorted(kind_ids):
        async with store.locked(kind_id) as conn:
            changed = await store.changed_kinds(conn)
            left_alone = await _left_alone(conn, kind_id, changed, at)
        if rule.will_mute(_state(kind_id, changed), left_alone):
            names.append(KINDS[kind_id].name)
    return names


async def sent(rows: list[Record]) -> None:
    """The gateway took what waited."""
    at = now()
    changed = await store.changed_kinds()
    whys = [
        f"{rule.reason(_state(row['kind'], changed))}. Waited from {_local(row['at']):%H:%M}"
        for row in rows
    ]
    await store.mark_sent([(row["id"], why) for row, why in zip(rows, whys, strict=True)], at)
