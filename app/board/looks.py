"""What changed on a project's page since Pryce's last visit to it (migration 066)."""

import json
import uuid
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any

from app.board import project_road, projects
from app.board.plan_map import MapError
from app.db import get_pool

VISIT = timedelta(minutes=10)
MAX_OPENED = 200

_WAITING_OR_WORKING = ("needs_me", "in_flight")
_MARKED = ("done", *_WAITING_OR_WORKING)


def _asks(waits: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """What each card that waits for him wants."""
    return {w["card_id"]: w["kind"] for w in waits if w["card_id"]}


def _step_status(step: Mapping[str, Any]) -> str:
    """The step's status, a stop that asks for something only once its turn comes."""
    return "next" if step["later"] and step["status"] == "needs_me" else step["status"]


def _page(body: Mapping[str, Any]) -> dict[str, Any]:
    """What a map answer says, as a look stores it."""
    return {
        "cards": {c["id"]: c["status"] for c in body["cards"]},
        "asks": _asks(body["waits"]),
        "steps": {s["id"]: _step_status(s) for s in body["road"]["steps"]},
        "past": [entry["id"] for entry in body["past"]],
        "parts": [p["id"] for p in body["map"]["parts"]] if body["map"] else [],
    }


def _stored(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "since": row["since"],
        "looked_at": row["looked_at"],
        "opened": json.loads(row["opened"]),
        "before": json.loads(row["before"]) if row["before"] else None,
        "seen": json.loads(row["seen"]),
    }


async def look(slug: str, opened: str | None = None) -> dict[str, Any] | None:
    """Store the page as looked at now, starting a new visit after `VISIT`; returns its `moved`."""
    try:
        body = await projects.get_map(slug)
    except MapError as e:
        raise projects.ProjectError(str(e)) from e
    row = await get_pool().fetchrow(
        """
        INSERT INTO project_looks AS l (project_id, looked_at, opened, seen)
        SELECT id, NOW(), $2::jsonb, $3::jsonb FROM projects WHERE slug = $1
        ON CONFLICT (project_id) DO UPDATE SET
            since = CASE WHEN EXCLUDED.looked_at - l.looked_at > $4
                         THEN l.looked_at ELSE l.since END,
            before = CASE WHEN EXCLUDED.looked_at - l.looked_at > $4
                          THEN l.seen ELSE l.before END,
            opened = CASE
                WHEN EXCLUDED.looked_at - l.looked_at > $4 THEN EXCLUDED.opened
                WHEN l.opened @> EXCLUDED.opened OR jsonb_array_length(l.opened) >= $5
                    THEN l.opened
                ELSE l.opened || EXCLUDED.opened
            END,
            seen = EXCLUDED.seen,
            looked_at = EXCLUDED.looked_at
        RETURNING since, looked_at, opened, before, seen
        """,
        slug,
        json.dumps([opened] if opened else []),
        json.dumps(_page(body)),
        VISIT,
        MAX_OPENED,
    )
    if row is None:
        raise projects.ProjectError(f"no project {slug!r}")
    return moved(_stored(row), body)


async def read(project_ids: list[uuid.UUID]) -> dict[uuid.UUID, dict[str, Any]]:
    """Each project's look by id; a project never looked at is left out."""
    if not project_ids:
        return {}
    rows = await get_pool().fetch(
        "SELECT project_id, since, looked_at, opened, before, seen FROM project_looks "
        "WHERE project_id = ANY($1::uuid[])",
        project_ids,
    )
    return {r["project_id"]: _stored(r) for r in rows}


def _changed_cards(
    then: Mapping[str, Any], cards: Mapping[str, str], asks: Mapping[str, str]
) -> list[str]:
    """The cards that finished, started or wait for him since `then`, or now want something else."""
    was, wanted = then["cards"], then["asks"]
    return [
        i
        for i, status in cards.items()
        if (status in _MARKED and was.get(i) != status)
        or (i in asks and i in wanted and asks[i] != wanted[i])
    ]


def _changed_steps(
    before: Mapping[str, Any], body: Mapping[str, Any], page: Mapping[str, Any], cards: list[str]
) -> list[str]:
    """The steps that finished or came alive; one the road didn't have needs a changed card."""
    past, was = set(before["past"]), before["steps"]
    found = [s for s in body["past"] if s["id"] not in past]
    found += [
        s
        for s in body["road"]["steps"]
        if page["steps"][s["id"]] in _WAITING_OR_WORKING
        and was.get(s["id"]) not in _WAITING_OR_WORKING
    ]
    return [
        s["id"]
        for s in found
        if s["id"] in was or s["id"] in past or not set(cards).isdisjoint(s["cards"])
    ]


def moved(look: Mapping[str, Any] | None, body: Mapping[str, Any]) -> dict[str, Any] | None:
    """The map's `moved`: how its `body` differs from the last visit's page, None without one."""
    if not look or look["since"] is None:
        return None
    before, page = look["before"], _page(body)
    cards = _changed_cards(before, page["cards"], page["asks"])
    return {
        "since": look["since"].isoformat(),
        "cards": cards,
        "steps": _changed_steps(before, body, page, cards),
        "parts": [i for i in page["parts"] if i not in before["parts"]],
        "opened": look["opened"],
    }


def counted(
    look: Mapping[str, Any] | None,
    cards: Iterable[Mapping[str, Any]],
    waits: Iterable[Mapping[str, Any]],
    moves: Mapping[str, datetime],
    now: datetime,
) -> dict[str, Any] | None:
    """A listed project's `moved`: how many of its cards changed since its last look, or None."""
    if not look:
        return None
    statuses = {
        c["id"]: project_road._card_status(c | {"moved_at": moves.get(c["id"])}, now) for c in cards
    }
    count = len(_changed_cards(look["seen"], statuses, _asks(waits)))
    return {"since": look["looked_at"].isoformat(), "count": count} if count else None
