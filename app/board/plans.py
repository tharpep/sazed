"""Plans on the board (migration 023): versions with an author and a reason, sections to cards."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from app.board import names, plan_map, plan_text, service, store
from app.board.plan_map import MapError
from app.db import get_pool

STATES = ("draft", "active", "done", "superseded")
STALE_AFTER = timedelta(days=14)


class PlanError(ValueError):
    pass


_SELECT = """
    SELECT p.*, pr.slug AS project_slug, pr.title AS project_title,
           v.author AS last_author, v.reason AS last_reason, v.created_at AS last_saved_at,
           EXISTS (
               SELECT 1 FROM plan_versions
               WHERE plan_id = p.id AND version = p.current_version AND map IS NOT NULL
           ) AS has_map
    FROM plans p
    LEFT JOIN projects pr ON pr.id = p.project_id
    LEFT JOIN LATERAL (
        SELECT author, reason, created_at FROM plan_versions
        WHERE plan_id = p.id AND kind = 'body' ORDER BY version DESC LIMIT 1
    ) v ON TRUE
"""


def _summary(row: dict[str, Any], cards: list[dict[str, Any]]) -> dict[str, Any]:
    mine = [c for c in cards if c.get("plan_id") == str(row["id"])]
    saved = row["last_saved_at"]
    moved = [c for c in mine if saved and c["updated_at"] > saved]
    stale = bool(
        row["state"] == "active" and saved and moved and datetime.now(UTC) - saved > STALE_AFTER
    )
    return {
        "id": str(row["id"]),
        "slug": row["slug"],
        "title": row["title"],
        "state": row["state"],
        "project": row["project_slug"],
        "project_title": row["project_title"],
        "workstream_id": str(row["workstream_id"]) if row["workstream_id"] else None,
        "version": row["current_version"],
        "last_author": row["last_author"],
        "last_reason": row["last_reason"],
        "last_saved_at": saved,
        "has_map": row["has_map"],
        "cards_total": len(mine),
        "cards_done": sum(c["stage"] == "done" for c in mine),
        "cards_moved_since": len(moved),
        "stale": stale,
    }


async def _cards() -> list[dict[str, Any]]:
    return await service.cards(all_done=True)


async def list_plans(project: str | None = None, state: str | None = None) -> list[dict[str, Any]]:
    rows = await get_pool().fetch(
        _SELECT
        + """
        WHERE ($1::text IS NULL OR pr.slug = $1) AND ($2::text IS NULL OR p.state = $2)
        ORDER BY (p.state = 'active') DESC, v.created_at DESC NULLS LAST
        """,
        project,
        state,
    )
    cards = await _cards()
    return [_summary(dict(r), cards) for r in rows]


async def _row(slug: str) -> dict[str, Any]:
    rec = await get_pool().fetchrow(_SELECT + " WHERE p.slug = $1", slug)
    if rec is None:
        raise PlanError(f"no plan {slug!r}")
    return dict(rec)


async def _body(plan_id: uuid.UUID, version: int) -> str:
    body = await get_pool().fetchval(
        "SELECT body FROM plan_versions WHERE plan_id = $1 AND version = $2", plan_id, version
    )
    if body is None:
        raise PlanError(f"no version {version}")
    return body


async def get_plan(slug: str, version: int | None = None) -> dict[str, Any]:
    """One plan at a version (default the latest): body, sections with their cards, summary."""
    return await _plan(slug, version, await _cards())


async def _plan(slug: str, version: int | None, cards: list[dict[str, Any]]) -> dict[str, Any]:
    row = await _row(slug)
    v = version or row["current_version"]
    body = await _body(row["id"], v)
    out = _summary(row, cards) | {"shown_version": v, "body": body}
    mine = [c for c in cards if c.get("plan_id") == str(row["id"])]
    old_bodies: dict[int, str] = {}
    secs = []
    for s in plan_text.sections(body):
        linked = []
        for c in [c for c in mine if c.get("plan_section") == s["id"]]:
            changed = False
            filed = c.get("plan_version")
            if filed and filed < row["current_version"]:
                if filed not in old_bodies:
                    old_bodies[filed] = await _body(row["id"], filed)
                then = plan_text.section_text(old_bodies[filed], s["id"])
                changed = then is not None and plan_text._norm(then) != plan_text._norm(s["text"])
            linked.append(c | {"section_changed_since_filed": changed})
        secs.append(
            {
                "id": s["id"],
                "title": s["title"],
                "level": s["level"],
                "text": s["text"],
                "cards": linked,
            }
        )
    out["preamble"] = plan_text.preamble(body)
    out["sections"] = secs
    out["unlinked_cards"] = [
        c
        for c in mine
        if not c.get("plan_section") or c["plan_section"] not in {s["id"] for s in secs}
    ]
    return out


async def versions(slug: str) -> list[dict[str, Any]]:
    row = await _row(slug)
    rows = await get_pool().fetch(
        "SELECT version, kind, author, reason, created_at, length(body) AS chars "
        "FROM plan_versions WHERE plan_id = $1 ORDER BY version DESC",
        row["id"],
    )
    return [dict(r) for r in rows]


async def diff(slug: str, a: int, b: int) -> dict[str, Any]:
    row = await _row(slug)
    meta = {r["version"]: r for r in await versions(slug)}
    if a not in meta or b not in meta:
        raise PlanError("both versions must exist")
    old, new = await _body(row["id"], a), await _body(row["id"], b)
    return {"from": meta[a], "to": meta[b], "blocks": plan_text.diff(old, new)}


async def create(
    *,
    slug: str,
    title: str,
    body: str,
    author: str,
    reason: str,
    project: str | None = None,
    workstream_id: uuid.UUID | None = None,
    state: str = "draft",
) -> dict[str, Any]:
    pool = get_pool()
    if await pool.fetchval("SELECT 1 FROM plans WHERE slug = $1", slug):
        raise PlanError(f"plan {slug!r} already exists")
    project_id = None
    if project:
        project_id = await pool.fetchval("SELECT id FROM projects WHERE slug = $1", project)
        if project_id is None:
            raise PlanError(f"no project {project!r}")
    async with pool.acquire() as conn, conn.transaction():
        pid = await conn.fetchval(
            "INSERT INTO plans (slug, title, project_id, workstream_id, state, current_version) "
            "VALUES ($1, $2, $3, $4, $5, 1) RETURNING id",
            slug,
            title,
            project_id,
            workstream_id,
            state,
        )
        await conn.execute(
            "INSERT INTO plan_versions (plan_id, version, body, author, reason) "
            "VALUES ($1, 1, $2, $3, $4)",
            pid,
            body,
            author,
            reason,
        )
    return await get_plan(slug)


async def save(
    slug: str, *, body: str, author: str, reason: str, expected_version: int | None = None
) -> dict[str, Any]:
    """A new version. Refuses a stale base, a no-op, and a rewrite that doesn't say it is one."""
    row = await _row(slug)
    current = row["current_version"]
    if expected_version is not None and expected_version != current:
        raise PlanError(
            f"the plan moved to v{current} since you read v{expected_version}; "
            "read it again and reapply your change"
        )
    old = await _body(row["id"], current)
    if plan_text._norm(old) == plan_text._norm(body):
        raise PlanError("nothing changed")
    if plan_text.is_rewrite(old, body) and not reason.lower().startswith("rewrite:"):
        raise PlanError(
            "this replaces more than half the plan; start the reason with "
            "'rewrite:' if that's intended"
        )
    async with get_pool().acquire() as conn, conn.transaction():
        new = await conn.fetchval(
            "UPDATE plans SET current_version = current_version + 1, updated_at = NOW() "
            "WHERE id = $1 AND current_version = $2 RETURNING current_version",
            row["id"],
            current,
        )
        if new is None:
            raise PlanError("another save landed first; read it again")
        carried = await conn.fetchval(
            "SELECT map FROM plan_versions WHERE plan_id = $1 AND version = $2",
            row["id"],
            current,
        )
        await conn.execute(
            "INSERT INTO plan_versions (plan_id, version, body, author, reason, kind, map) "
            "VALUES ($1, $2, $3, $4, $5, 'body', $6::jsonb)",
            row["id"],
            new,
            body,
            author,
            reason,
            carried,
        )
    return await get_plan(slug)


async def update(slug: str, **fields: Any) -> dict[str, Any]:
    row = await _row(slug)
    sets, args = [], []
    if "project" in fields:
        project = fields.pop("project")
        pid = await get_pool().fetchval("SELECT id FROM projects WHERE slug = $1", project)
        if project and pid is None:
            raise PlanError(f"no project {project!r}")
        fields["project_id"] = pid
    for key, value in fields.items():
        if key not in ("title", "state", "project_id", "workstream_id"):
            raise PlanError(f"can't update {key}")
        args.append(value)
        sets.append(f"{key} = ${len(args)}")
    if sets:
        args.append(row["id"])
        await get_pool().execute(
            f"UPDATE plans SET {', '.join(sets)}, updated_at = NOW() WHERE id = ${len(args)}",
            *args,
        )
    return await get_plan(slug)


async def plan_id(slug: str) -> uuid.UUID:
    return (await _row(slug))["id"]


async def read_plan(slug: str, version: int | None = None) -> dict[str, Any]:
    """get_plan plus the plan's map resolved from the same one read of the cards."""
    cards = await _cards()
    out = await _plan(slug, version, cards)
    stored = await get_pool().fetchval(
        "SELECT map FROM plan_versions WHERE plan_id = $1 AND version = $2",
        uuid.UUID(out["id"]),
        out["shown_version"],
    )
    sections = [s["id"] for s in out["sections"]]
    out["map"] = await _resolved(out["id"], stored, sections, cards)
    return out


async def _resolved(
    plan: str, stored: str | None, sections: list[str], cards: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """The stored map with each stop's status from the cards; items off the board cost one query."""
    if stored is None:
        return None
    m = json.loads(stored)
    return plan_map.resolve(m, cards + await _off_board([plan], [m], cards), sections, plan)


async def _off_board(
    plan_ids: list[str], maps: list[dict[str, Any]], cards: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The items these maps link that the board's cards leave out, in at most one query."""
    seen = {c["id"] for c in cards}
    links = [link for m in maps for stop in m["stops"] for link in stop.get("links", [])]
    missing = {
        uuid.UUID(link.removeprefix("item:"))
        for link in links
        if link.startswith("item:") and link not in seen
    }
    linked = sorted(
        {link.removeprefix("section:") for link in links if link.startswith("section:")}
    )
    if not (missing or linked):
        return []
    rows = await get_pool().fetch(
        "SELECT id, title, status, plan_id, plan_section, short, short_for FROM backlog_items "
        "WHERE (id = ANY($1::uuid[]) "
        "OR (plan_id = ANY($2::uuid[]) AND plan_section = ANY($3::text[]))) "
        "AND status = ANY($4::text[])",
        list(missing),
        [uuid.UUID(p) for p in plan_ids],
        linked,
        list(store.OFF_BOARD),
    )
    return [
        {
            "id": f"item:{r['id']}",
            "title": r["title"],
            "short": names.shown(r),
            "stage": r["status"],
            "plan_id": str(r["plan_id"]) if r["plan_id"] else None,
            "plan_section": r["plan_section"],
        }
        for r in rows
    ]


async def current_maps(slugs: list[str], cards: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The resolved current map of each of these plans that has one, in at most two queries."""
    if not slugs:
        return {}
    rows = await get_pool().fetch(
        "SELECT p.slug, p.id, v.body, v.map FROM plans p "
        "JOIN plan_versions v ON v.plan_id = p.id AND v.version = p.current_version "
        "WHERE p.slug = ANY($1::text[]) AND v.map IS NOT NULL",
        slugs,
    )
    found = [(r["slug"], str(r["id"]), r["body"], json.loads(r["map"])) for r in rows]
    cards = cards + await _off_board([f[1] for f in found], [f[3] for f in found], cards)
    return {
        slug: plan_map.resolve(m, cards, [s["id"] for s in plan_text.sections(body)], plan)
        for slug, plan, body, m in found
    }


async def _map_row(slug: str) -> dict[str, Any]:
    try:
        return await _row(slug)
    except PlanError as e:
        raise MapError(str(e), 404) from e


async def get_map(
    slug: str, version: int | None = None, *, cards: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """A plan's map at a version (default the latest), resolved from the board."""
    row = await _map_row(slug)
    v = version or row["current_version"]
    found = await get_pool().fetchrow(
        "SELECT body, map FROM plan_versions WHERE plan_id = $1 AND version = $2", row["id"], v
    )
    if found is None:
        raise MapError(f"no version {v}", 404)
    sections = [s["id"] for s in plan_text.sections(found["body"])]
    cards = await _cards() if cards is None else cards
    resolved = await _resolved(str(row["id"]), found["map"], sections, cards)
    return {"slug": slug, "version": v, "map": resolved}


def _links(m: dict[str, Any] | None) -> set[str]:
    return {link for stop in m["stops"] for link in stop.get("links", [])} if m else set()


async def _check_links(new: dict[str, Any], old: dict[str, Any] | None, body: str) -> None:
    """Each link this patch adds names a card that exists or a section of the plan's body."""
    added = _links(new) - _links(old)
    sections = {s["id"] for s in plan_text.sections(body)}
    for link in sorted(added):
        if link.startswith("section:") and link.removeprefix("section:") not in sections:
            raise MapError(f"no section {link.removeprefix('section:')!r} in this plan")
    cards = [uuid.UUID(link.removeprefix("item:")) for link in added if link.startswith("item:")]
    if not cards:
        return
    found = await get_pool().fetch("SELECT id FROM backlog_items WHERE id = ANY($1::uuid[])", cards)
    gone = set(cards) - {r["id"] for r in found}
    if gone:
        raise MapError(f"no card item:{sorted(gone, key=str)[0]}")


async def patch_map(
    slug: str,
    *,
    ops: list[dict[str, Any]],
    author: str,
    reason: str,
    expected_version: int | None = None,
) -> dict[str, Any]:
    """A new version of kind map: the body copied, the map changed by `ops`, same version check."""
    row = await _map_row(slug)
    current = row["current_version"]
    if expected_version is not None and expected_version != current:
        raise MapError(
            f"the plan moved to v{current} since you read v{expected_version}; "
            "read it again and reapply your change",
            409,
        )
    found = await get_pool().fetchrow(
        "SELECT body, map FROM plan_versions WHERE plan_id = $1 AND version = $2",
        row["id"],
        current,
    )
    if found is None:
        raise MapError(f"no version {current}", 404)
    old = json.loads(found["map"]) if found["map"] else None
    new = plan_map.apply(old, ops, reason)
    await _check_links(new, old, found["body"])
    async with get_pool().acquire() as conn, conn.transaction():
        version = await conn.fetchval(
            "UPDATE plans SET current_version = current_version + 1, updated_at = NOW() "
            "WHERE id = $1 AND current_version = $2 RETURNING current_version",
            row["id"],
            current,
        )
        if version is None:
            raise MapError("another save landed first; read it again", 409)
        await conn.execute(
            "INSERT INTO plan_versions (plan_id, version, body, author, reason, kind, map) "
            "VALUES ($1, $2, $3, $4, $5, 'map', $6::jsonb)",
            row["id"],
            version,
            found["body"],
            author,
            reason,
            json.dumps(new),
        )
    return await get_map(slug, version)
