"""What moved on a project since Pryce was last on its page (migration 066)."""

import json
import uuid
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any

from app.board import project_road, projects
from app.db import get_pool

VISIT = timedelta(minutes=10)
MAX_OPENED = 200

_WAITING_OR_WORKING = ("needs_me", "in_flight")


async def look(slug: str, opened: str | None = None) -> None:
    """Record that the project's page is being looked at, starting a new visit after `VISIT`."""
    found = await get_pool().fetchval(
        """
        INSERT INTO project_looks AS l (project_id, looked_at, opened, parts, seen)
        SELECT p.id, NOW(), $2::jsonb, ids.ids, ids.ids
        FROM projects p
        CROSS JOIN LATERAL (
            SELECT COALESCE(jsonb_agg(part -> 'id'), '[]'::jsonb) AS ids
            FROM jsonb_array_elements(p.map -> 'parts') AS part
        ) AS ids
        WHERE p.slug = $1
        ON CONFLICT (project_id) DO UPDATE SET
            since = CASE WHEN EXCLUDED.looked_at - l.looked_at > $3
                         THEN l.looked_at ELSE l.since END,
            parts = CASE WHEN EXCLUDED.looked_at - l.looked_at > $3
                         THEN l.seen ELSE l.parts END,
            opened = CASE
                WHEN EXCLUDED.looked_at - l.looked_at > $3 THEN EXCLUDED.opened
                WHEN l.opened @> EXCLUDED.opened OR jsonb_array_length(l.opened) >= $4
                    THEN l.opened
                ELSE l.opened || EXCLUDED.opened
            END,
            seen = EXCLUDED.seen,
            looked_at = EXCLUDED.looked_at
        RETURNING project_id
        """,
        slug,
        json.dumps([opened] if opened else []),
        VISIT,
        MAX_OPENED,
    )
    if found is None:
        raise projects.ProjectError(f"no project {slug!r}")


async def read(project_ids: list[uuid.UUID]) -> dict[uuid.UUID, dict[str, Any]]:
    """Each project's look by id; a project never looked at is left out."""
    if not project_ids:
        return {}
    rows = await get_pool().fetch(
        "SELECT project_id, since, looked_at, opened, parts FROM project_looks "
        "WHERE project_id = ANY($1::uuid[])",
        project_ids,
    )
    return {
        r["project_id"]: {
            "since": r["since"],
            "looked_at": r["looked_at"],
            "opened": json.loads(r["opened"]),
            "parts": json.loads(r["parts"]),
        }
        for r in rows
    }


def _moved_after(
    card_id: str,
    status: str,
    done_at: datetime | None,
    turned: Mapping[str, datetime],
    since: datetime,
) -> bool:
    if status == "done":
        at = done_at
    else:
        at = turned.get(card_id) if status in _WAITING_OR_WORKING else None
    return bool(at and at > since)


def _newly_busy(step: Mapping[str, Any], status: Mapping[str, str], moved_ids: set[str]) -> bool:
    """Whether only cards that moved make this open step wait or work."""
    if step.get("needs") or step["status"] not in _WAITING_OR_WORKING:
        return False
    busy = {i for i in step["cards"] if status.get(i) in (*_WAITING_OR_WORKING, "stalled")}
    return bool(busy) and busy <= moved_ids


def moved(
    look: Mapping[str, Any] | None,
    body: Mapping[str, Any],
    turned: Mapping[uuid.UUID, datetime],
    now: datetime,
) -> dict[str, Any] | None:
    """The map's `moved`: what of its `body` changed since the last visit, or None."""
    since = look["since"] if look else None
    if since is None:
        return None
    by_card = projects._by_card_id(turned)
    cards = [
        c["id"]
        for c in body["cards"]
        if _moved_after(c["id"], c["status"], c["done_at"], by_card, since)
    ]
    status = {c["id"]: c["status"] for c in body["cards"]}
    done_at = {c["id"]: c["done_at"] for c in body["cards"]}
    steps = [
        entry["id"]
        for entry in body["past"]
        if any(done_at.get(i) and done_at[i] > since for i in entry["cards"])
    ]
    steps += [s["id"] for s in body["road"]["steps"] if _newly_busy(s, status, set(cards))]
    mapped = body["map"]["parts"] if body["map"] else []
    parts = [p["id"] for p in mapped if p["id"] not in look["parts"]]
    if not (cards or steps or parts):
        return None
    return {
        "since": since.isoformat(),
        "cards": cards,
        "steps": steps,
        "parts": parts,
        "opened": look["opened"],
    }


def counted(
    look: Mapping[str, Any] | None,
    cards: Iterable[Mapping[str, Any]],
    moves: Mapping[str, datetime],
    turned: Mapping[str, datetime],
    now: datetime,
) -> dict[str, Any] | None:
    """A listed project's `moved`: how many of its cards moved since its last look, or None."""
    if not look:
        return None
    since = look["looked_at"]
    count = sum(
        _moved_after(
            c["id"],
            project_road._card_status(c | {"moved_at": moves.get(c["id"])}, now),
            c["done_at"],
            turned,
            since,
        )
        for c in cards
    )
    return {"since": since.isoformat(), "count": count} if count else None
