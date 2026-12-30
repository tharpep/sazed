"""Projects and workstreams (migration 021): reads with computed rollups, and the writes agents
and the console use to keep them current."""

import asyncio
import json
import uuid
from datetime import UTC, datetime
from typing import Any

from app.board import lines, looks, plans, project_map, project_road, rollup, service, waits
from app.board import store as board_store
from app.board.plan_map import MapError
from app.db import get_pool


class ProjectError(ValueError):
    pass


class StaleNote(ProjectError):
    def __init__(self, text: str | None, at: datetime | None) -> None:
        saved = f"saved {at.isoformat()}: {text}" if at else "there is none"
        super().__init__(f"the project's note is not the one you read; {saved}")
        self.text, self.at = text, at


_PROJECT_FIELDS = {"title", "summary", "state", "rank", "repos", "plan", "latest_update"}
_WORKSTREAM_FIELDS = {"title", "summary", "position", "state", "depends_on"}


class Listed(list):
    """The projects, with the board they were read from, which the live feed reads too."""

    def __init__(
        self,
        projects: list[dict[str, Any]],
        cards: dict[str, dict[str, Any]],
        moved: dict[str, datetime],
        parts: dict[str, list[dict[str, str]]],
    ) -> None:
        super().__init__(projects)
        self.cards, self.moved, self.parts = cards, moved, parts


async def _rows(include_closed: bool) -> list[dict[str, Any]]:
    rows = await get_pool().fetch(
        """
        SELECT * FROM projects
        WHERE $1 OR state IN ('active', 'paused')
        ORDER BY rank NULLS LAST, created_at
        """,
        include_closed,
    )
    return [dict(r) for r in rows]


async def _workstreams(project_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[dict[str, Any]]]:
    rows = await get_pool().fetch(
        "SELECT * FROM workstreams WHERE project_id = ANY($1::uuid[]) ORDER BY position",
        project_ids,
    )
    result: dict[uuid.UUID, list[dict[str, Any]]] = {}
    for r in rows:
        result.setdefault(r["project_id"], []).append(dict(r))
    return result


async def _plan_saves(project_ids: list[uuid.UUID]) -> dict[uuid.UUID, datetime]:
    rows = await get_pool().fetch(
        """
        SELECT p.project_id, MAX(v.created_at) AS saved_at
        FROM plans p JOIN plan_versions v ON v.plan_id = p.id
        WHERE p.project_id = ANY($1::uuid[]) AND v.kind = 'body'
        GROUP BY p.project_id
        """,
        project_ids,
    )
    return {r["project_id"]: r["saved_at"] for r in rows}


def _card_uuid(card: dict[str, Any]) -> uuid.UUID | None:
    kind, _, raw = card["id"].partition(":")
    return uuid.UUID(raw) if kind == "item" else None


def _by_workstream(cards: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    result: dict[str, list[dict[str, Any]]] = {}
    for card in cards:
        if card.get("workstream_id"):
            result.setdefault(card["workstream_id"], []).append(card)
    return result


async def _parked(project_ids: list[uuid.UUID]) -> dict[str, int]:
    """Each step's number of parked cards, which the board's cards leave out."""
    if not project_ids:
        return {}
    rows = await get_pool().fetch(
        """
        SELECT b.workstream_id, COUNT(*) AS parked
        FROM backlog_items b JOIN workstreams w ON w.id = b.workstream_id
        WHERE b.status = 'parked' AND w.project_id = ANY($1::uuid[])
        GROUP BY b.workstream_id
        """,
        project_ids,
    )
    return {str(r["workstream_id"]): r["parked"] for r in rows}


def _for_lines(
    project: dict[str, Any],
    moves: dict[uuid.UUID, datetime],
    made: dict[str, datetime],
    parked: dict[str, int],
) -> dict[str, Any]:
    """A copy of the project as `lines` reads it, so what it adds is not sent out."""
    steps = [
        step
        | {
            "parked": parked.get(step["id"], 0),
            "cards": [
                card
                | {
                    "moved_at": moves.get(_card_uuid(card)),
                    "created_at": made.get(card["id"], card.get("created_at")),
                }
                for card in step["cards"]
            ],
        }
        for step in project["workstreams"]
    ]
    return project | {"workstreams": steps}


def _the_map(row: dict[str, Any]) -> dict[str, Any] | None:
    return json.loads(row["map"]) if row.get("map") else None


def _road_slugs(row: dict[str, Any]) -> list[str]:
    """The plans a project's road may be drawn from, the one its map names first."""
    named = (_the_map(row) or {}).get("road")
    return [slug for slug in (named, row.get("plan")) if slug]


async def _roads(
    rows: list[dict[str, Any]], cards: list[dict[str, Any]]
) -> dict[uuid.UUID, dict[str, Any]]:
    """Each project's road as a resolved plan map, read for all projects at once."""
    wanted = {row["id"]: _road_slugs(row) for row in rows}
    maps = await plans.current_maps(sorted({s for slugs in wanted.values() for s in slugs}), cards)
    return {
        project_id: maps[slug]
        for project_id, slugs in wanted.items()
        if (slug := next((s for s in slugs if s in maps), None))
    }


def _waits(
    workstreams: list[dict[str, Any]],
    by_id: dict[str, dict[str, Any]],
    moved: dict[str, datetime],
    stops: list[dict[str, Any]],
    *,
    step_of: dict[str, str | None],
    part_of: dict[str, str | None],
) -> list[dict[str, Any]]:
    """One project's `waits`, from its steps' cards and its road's asking stops."""
    own = [
        card
        for w in workstreams
        for c in w["cards"]
        if waits.stands(card := by_id[c["id"]], w["state"])
    ]
    return waits.listed(own, stops, moved=moved, step_of=step_of, part_of=part_of)


def _by_card_id(turned: dict[uuid.UUID, datetime]) -> dict[str, datetime]:
    return {f"item:{item_id}": at for item_id, at in turned.items()}


async def _build(
    rows: list[dict[str, Any]],
    with_cards: bool,
    *,
    read: tuple[list[dict[str, Any]], dict[uuid.UUID, datetime]] | None = None,
    with_lines: bool = False,
    with_waits: bool = True,
    with_moved: bool = False,
) -> Listed:
    """The rolled-up projects; `with_lines` needs `with_waits`, which reads the roads."""
    ids = [r["id"] for r in rows]
    made: dict[str, datetime] = {}
    active: set[str] = set()
    turned: dict[uuid.UUID, datetime] = {}
    cards, moves = read or await asyncio.gather(
        service.cards(all_done=True, made=made, active_plans=active),
        board_store.last_moves(turned),
    )
    streams, plan_saves = await asyncio.gather(_workstreams(ids), _plan_saves(ids))
    by_ws = _by_workstream(cards)
    roads, parked, seen = await asyncio.gather(
        _roads(rows if with_waits else [], cards),
        _parked(ids if with_lines else []),
        looks.read(ids if with_moved else []),
    )
    by_id = waits.stamped(cards, active)
    moved_by_id = _by_card_id(turned)
    heard_by_id = _by_card_id(moves) if with_moved else {}
    step_of = {c["id"]: c.get("workstream_id") for c in cards}
    now = datetime.now(UTC)
    result = []
    parts: dict[str, list[dict[str, str]]] = {}
    for row in rows:
        steps = rollup.workstreams(streams.get(row["id"], []), by_ws)
        moved = [
            moves[card_id]
            for step in steps
            for card in step["cards"]
            if (card_id := _card_uuid(card)) in moves
        ]
        project = rollup.project(
            row, steps, now, plan_saved_at=plan_saves.get(row["id"]), card_moves=moved
        )
        road = roads.get(row["id"])
        if with_lines:
            read_by_lines = _for_lines(project, moves, made, parked)
            order = project_road.road_cards(road, by_id) if road and row.get("map") else []
            project["lines"] = lines.lines(read_by_lines, now, order)
        if with_waits:
            the_map = _the_map(row)
            project["waits"] = _waits(
                steps,
                by_id,
                moved_by_id,
                project_road.asking(the_map, road, steps, cards) if road else [],
                step_of=step_of,
                part_of=project_road.card_parts(the_map, road, steps, cards) if the_map else {},
            )
            if the_map:
                parts[row["slug"]] = [{"id": p["id"], "name": p["name"]} for p in the_map["parts"]]
        if with_moved:
            shown = dict.fromkeys(card["id"] for step in steps for card in step["cards"])
            shown |= dict.fromkeys(project_road.drawn_cards(road, by_id) if road else [])
            on_page = [by_id[i] for i in shown if i in by_id]
            project["moved"] = looks.counted(
                seen.get(row["id"]), on_page, project["waits"], heard_by_id, now
            )
        if not with_cards:
            for step in steps:
                step.pop("cards")
        result.append(project)
    return Listed(result, by_id, moved_by_id, parts)


def _stamp_moves(cards: list[dict[str, Any]], moves: dict[uuid.UUID, datetime]) -> None:
    for card in cards:
        card_id = _card_uuid(card)
        card["moved_at"] = moves.get(card_id) if card_id else None


async def board() -> dict[str, Any]:
    """GET /board: the board's cards carrying `moved_at`, `tier` and `ready`, plus `next_ready`."""
    read, rows, moves = await asyncio.gather(
        service.read(all_done=True), _rows(True), board_store.last_moves()
    )
    cards = read.cards
    built = await _build(rows, with_cards=False, read=(cards, moves), with_waits=False)
    homes = rollup.step_homes(built)
    _stamp_moves(cards, moves)
    for card in cards:
        card |= rollup.card_tier_and_ready(card, homes)
    shown = service.within_done_window(cards)
    return service.board(shown) | {"next_ready": sum(c["ready"] for c in shown)}


async def list_projects(
    include_closed: bool = False, with_lines: bool = True, with_moved: bool = False
) -> list[dict[str, Any]]:
    return await _build(
        await _rows(include_closed), with_cards=False, with_lines=with_lines, with_moved=with_moved
    )


async def get_project(slug: str) -> dict[str, Any] | None:
    row = await get_pool().fetchrow("SELECT * FROM projects WHERE slug = $1", slug)
    if row is None:
        return None
    return (await _build([dict(row)], with_cards=True, with_lines=True))[0]


async def _project_id(slug: str) -> uuid.UUID:
    pid = await get_pool().fetchval("SELECT id FROM projects WHERE slug = $1", slug)
    if pid is None:
        raise ProjectError(f"no project {slug!r}")
    return pid


async def create_project(*, slug: str, title: str, **fields: Any) -> dict[str, Any]:
    if await get_pool().fetchval("SELECT 1 FROM projects WHERE slug = $1", slug):
        raise ProjectError(f"project {slug!r} already exists")
    await get_pool().execute("INSERT INTO projects (slug, title) VALUES ($1, $2)", slug, title)
    if fields:
        await update_project(slug, **fields)
    return await get_project(slug)


async def lock_note(conn: Any, slug: str, note_seen: datetime | None) -> dict[str, Any]:
    """The note with its row locked; StaleNote when `note_seen` is given and is not its time."""
    row = await conn.fetchrow(
        "SELECT latest_update, latest_update_at FROM projects WHERE slug = $1 FOR UPDATE", slug
    )
    if note_seen is not None and note_seen != row["latest_update_at"]:
        raise StaleNote(row["latest_update"], row["latest_update_at"])
    return {"text": row["latest_update"], "at": row["latest_update_at"]}


async def write_note(conn: Any, slug: str, text: str) -> datetime:
    return await conn.fetchval(
        "UPDATE projects SET latest_update = $2, latest_update_at = NOW(), updated_at = NOW() "
        "WHERE slug = $1 RETURNING latest_update_at",
        slug,
        text,
    )


async def update_project(
    slug: str, *, note_seen: datetime | None = None, **fields: Any
) -> dict[str, Any]:
    pid = await _project_id(slug)
    sets, args = [], []
    for key, value in fields.items():
        if key not in _PROJECT_FIELDS:
            raise ProjectError(f"can't update {key}")
        args.append(value)
        sets.append(f"{key} = ${len(args)}")
    if "latest_update" in fields:
        sets.append("latest_update_at = NOW()")
    replaced = None
    if sets:
        args.append(pid)
        async with get_pool().acquire() as conn, conn.transaction():
            if note_seen is not None or "latest_update" in fields:
                old = await lock_note(conn, slug, note_seen)
                if "latest_update" in fields and old["text"]:
                    replaced = old
            await conn.execute(
                f"UPDATE projects SET {', '.join(sets)}, updated_at = NOW() "
                f"WHERE id = ${len(args)}",
                *args,
            )
    return await get_project(slug) | {"replaced": replaced}


async def _check_depends(project_id: uuid.UUID, ws_id: uuid.UUID | None, deps: list[uuid.UUID]):
    if ws_id is not None and ws_id in deps:
        raise ProjectError("a workstream can't depend on itself")
    found = await get_pool().fetchval(
        "SELECT count(*) FROM workstreams WHERE project_id = $1 AND id = ANY($2::uuid[])",
        project_id,
        deps,
    )
    if found != len(set(deps)):
        raise ProjectError("depends_on must name workstreams in the same project")


async def create_workstream(slug: str, *, title: str, **fields: Any) -> dict[str, Any]:
    pid = await _project_id(slug)
    deps = fields.pop("depends_on", None) or []
    await _check_depends(pid, None, deps)
    position = fields.pop("position", None)
    if position is None:
        position = await get_pool().fetchval(
            "SELECT COALESCE(MAX(position), 0) + 1 FROM workstreams WHERE project_id = $1", pid
        )
    ws_id = await get_pool().fetchval(
        """
        INSERT INTO workstreams (project_id, title, position, depends_on)
        VALUES ($1, $2, $3, $4) RETURNING id
        """,
        pid,
        title,
        position,
        deps,
    )
    if fields:
        await update_workstream(ws_id, **fields)
    return await workstream(ws_id)


async def update_workstream(ws_id: uuid.UUID, **fields: Any) -> dict[str, Any]:
    pid = await get_pool().fetchval("SELECT project_id FROM workstreams WHERE id = $1", ws_id)
    if pid is None:
        raise ProjectError(f"no workstream {ws_id}")
    if "depends_on" in fields:
        await _check_depends(pid, ws_id, fields["depends_on"])
    sets, args = [], []
    for key, value in fields.items():
        if key not in _WORKSTREAM_FIELDS:
            raise ProjectError(f"can't update {key}")
        args.append(value)
        sets.append(f"{key} = ${len(args)}")
    if sets:
        args.append(ws_id)
        await get_pool().execute(
            f"UPDATE workstreams SET {', '.join(sets)}, updated_at = NOW() WHERE id = ${len(args)}",
            *args,
        )
    return await workstream(ws_id)


async def workstream(ws_id: uuid.UUID) -> dict[str, Any]:
    """The workstream as its project's ladder shows it, cards included."""
    slug = await get_pool().fetchval(
        "SELECT p.slug FROM workstreams w JOIN projects p ON p.id = w.project_id WHERE w.id = $1",
        ws_id,
    )
    if slug is None:
        raise ProjectError(f"no workstream {ws_id}")
    found = await get_project(slug)
    step = next(w for w in found["workstreams"] if w["id"] == str(ws_id))
    return step | {"project": slug}


async def workstream_exists(ws_id: uuid.UUID) -> bool:
    return bool(await get_pool().fetchval("SELECT 1 FROM workstreams WHERE id = $1", ws_id))


def _no_project(slug: str) -> MapError:
    return MapError(f"no project {slug!r}", 404)


async def _road(slug: str | None, cards: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The plan map the road is drawn from, or None when there is no such plan or map."""
    if not slug:
        return None
    try:
        found = await plans.get_map(slug, cards=cards)
    except MapError as e:
        if e.status != 404:
            raise
        return None
    return {"slug": slug, "map": found["map"]} if found["map"] else None


async def get_map(slug: str) -> dict[str, Any]:
    """A project's map with its road, past and cards, from one read of the board."""
    rec = await get_pool().fetchrow("SELECT * FROM projects WHERE slug = $1", slug)
    if rec is None:
        raise _no_project(slug)
    row = dict(rec)
    row["map"] = json.loads(row["map"]) if row["map"] else None
    active: set[str] = set()
    turned: dict[uuid.UUID, datetime] = {}
    cards, moves, seen = await asyncio.gather(
        service.cards(all_done=True, active_plans=active),
        board_store.last_moves(turned),
        looks.read([row["id"]]),
    )
    _stamp_moves(cards, moves)
    streams = (await _workstreams([row["id"]])).get(row["id"], [])
    ladder = rollup.workstreams(streams, _by_workstream(cards))
    road = (row["map"] or {}).get("road")
    plan = await _road(road, cards) or await _road(row["plan"], cards)
    body = project_map.build(row, cards, ladder, plan, datetime.now(UTC))
    stops = project_road.asking(row["map"], plan["map"], ladder, cards) if plan else []
    body["waits"] = _waits(
        ladder,
        waits.stamped(cards, active),
        _by_card_id(turned),
        stops,
        step_of={c["id"]: c["step"] for c in body["cards"]},
        part_of={c["id"]: c["part"] for c in body["cards"]},
    )
    drawn = {s["id"] for s in body["road"]["steps"]}
    for wait in body["waits"]:
        if wait["kind"] == "say" and wait["step"] not in drawn:
            wait["step"] = None
    body["moved"] = looks.moved(seen.get(row["id"]), body)
    return body


async def write_map(db: Any, slug: str, map: Any, expected_version: int) -> bool:
    """save_map's write alone, for a caller's transaction; False when the map has moved on."""
    project_map.validate(map)
    saved = await db.fetchval(
        """
        UPDATE projects
        SET map = $3::jsonb, map_version = map_version + 1, map_saved_at = NOW(),
            updated_at = NOW()
        WHERE slug = $1 AND map_version = $2
        RETURNING id
        """,
        slug,
        expected_version,
        json.dumps(map),
    )
    return saved is not None


async def save_map(slug: str, map: Any, expected_version: int) -> dict[str, Any]:
    """Replace the whole map if it is still at `expected_version`; returns what get_map does."""
    if not await write_map(get_pool(), slug, map, expected_version):
        current = await get_pool().fetchval(
            "SELECT map_version FROM projects WHERE slug = $1", slug
        )
        if current is None:
            raise _no_project(slug)
        raise MapError(
            f"the map is at v{current}, not the v{expected_version} you read; "
            "read it again and reapply your change",
            409,
        )
    return await get_map(slug)


async def check_part(part: str, ws_id: uuid.UUID | None) -> None:
    """Raise MapError (422) unless the map of the workstream's project has this part."""
    stored = None
    if ws_id is not None:
        stored = await get_pool().fetchval(
            "SELECT p.map FROM workstreams w JOIN projects p ON p.id = w.project_id "
            "WHERE w.id = $1",
            ws_id,
        )
    if stored is None:
        raise MapError("a card takes a part only when its project has a map")
    ids = [p["id"] for p in json.loads(stored)["parts"]]
    if part not in ids:
        raise MapError(f"no part {part!r} in this project's map; its parts are {', '.join(ids)}")
