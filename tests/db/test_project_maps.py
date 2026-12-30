"""Project maps on Postgres: migration 062, the versioned save, the read built from real rows and
a card's `part` through the backlog routes. Runs where TEST_DATABASE_URL is set.

Interface under test: `projects.get_map(slug)` and `projects.save_map(slug, map, expected_version)`
return the body of GET /board/projects/{slug}/map and raise plan_map.MapError (404, 409, 422).
"""

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI
from fastapi.encoders import jsonable_encoder

from app.board import plans, projects
from app.board.plan_map import MapError
from app.routers import backlog as backlog_router
from app.routers import board as board_router

SLUG = "trail-map"
MAP = {
    "parts": [
        {"id": "place", "name": "Places", "what": "Where things are"},
        {"id": "path", "name": "Paths", "what": "How you get there"},
    ],
    "links": ["place > path"],
}
PART_IDS = ["place", "path"]

_CLEAR = (
    "DELETE FROM card_events",
    "DELETE FROM agent_session_events",
    "DELETE FROM agent_sessions",
    "DELETE FROM pr_snapshots",
    "DELETE FROM backlog_items",
    "DELETE FROM jobs",
    "DELETE FROM plans",
    "DELETE FROM projects",
)


@pytest.fixture
async def db(pool):
    for statement in _CLEAR:
        await pool.execute(statement)
    return pool


@pytest.fixture
async def http():
    app = FastAPI()
    app.include_router(board_router.router, prefix="/board")
    app.include_router(backlog_router.router, prefix="/backlog")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


async def project(slug=SLUG, the_map=MAP, **fields) -> str:
    """A project with one workstream, mapped unless `the_map` is None; the workstream's id."""
    await projects.create_project(slug=slug, title=slug.replace("-", " ").title(), **fields)
    step = await projects.create_workstream(slug, title="A first walk")
    if the_map:
        await projects.save_map(slug, the_map, 0)
    return step["id"]


async def read(slug=SLUG) -> dict:
    return jsonable_encoder(await projects.get_map(slug))


async def row(db, slug=SLUG) -> tuple:
    found = await db.fetchrow(
        "SELECT map, map_version, map_saved_at FROM projects WHERE slug = $1", slug
    )
    stored = json.loads(found["map"]) if found["map"] else None
    return stored, found["map_version"], found["map_saved_at"]


async def card(db, title="Oil the gate", **cols) -> str:
    base = {
        "type": "planned",
        "status": "new",
        "title": title,
        "fingerprint": title.lower(),
        "source": "console",
    } | cols
    marks = ", ".join(f"${i}" for i in range(1, len(base) + 1))
    found = await db.fetchval(
        f"INSERT INTO backlog_items ({', '.join(base)}) VALUES ({marks}) RETURNING id",
        *base.values(),
    )
    return f"item:{found}"


async def plan_with_map(slug: str, stops: list[dict] | None):
    await plans.create(
        slug=slug,
        title="The next walks",
        body="# The next walks\n\nWhat gets built next.\n",
        author="pryce",
        reason="first draft",
    )
    if stops is None:
        return
    drawn = {"lanes": [{"id": "main", "name": "Main"}], "stops": stops, "edges": []}
    await plans.patch_map(
        slug, ops=[{"op": "put_map", "map": drawn}], author="pryce", reason="draw the road"
    )


def gate(**fields) -> dict:
    return {"id": "gate", "lane": "main", "title": "Open the gate"} | fields


async def test_the_new_columns_have_their_types_and_defaults(db):
    cols = {
        (r["table_name"], r["column_name"]): r
        for r in await db.fetch(
            "SELECT table_name, column_name, data_type, is_nullable, column_default"
            " FROM information_schema.columns"
            " WHERE table_name IN ('projects', 'backlog_items')"
        )
    }
    kinds = {
        ("projects", "map"): ("jsonb", "YES"),
        ("projects", "map_version"): ("integer", "NO"),
        ("projects", "map_saved_at"): ("timestamp with time zone", "YES"),
        ("backlog_items", "part"): ("text", "YES"),
    }
    for key, expected in kinds.items():
        assert (cols[key]["data_type"], cols[key]["is_nullable"]) == expected, key
    assert cols[("projects", "map_version")]["column_default"] == "0"


async def test_a_project_without_a_map_reads_null_with_its_road_and_cards(db):
    step = await project(the_map=None)
    filed = await card(db, workstream_id=uuid.UUID(step))
    out = await read()
    assert (out["slug"], out["map"], out["version"], out["saved_at"]) == (SLUG, None, 0, None)
    assert out["road"]["plan"] is None
    assert [s["id"] for s in out["road"]["steps"]] == [step]
    assert [(c["id"], c["step"]) for c in out["cards"]] == [(filed, step)]


async def test_a_save_stores_the_whole_map_adds_a_version_and_returns_the_read(db):
    await project(the_map=None)
    saved = jsonable_encoder(await projects.save_map(SLUG, MAP, 0))
    stored, version, saved_at = await row(db)
    assert (stored, version) == (MAP, 1)
    assert saved_at is not None
    assert saved == await read()
    assert (saved["map"], saved["version"]) == (MAP, 1)

    smaller = {"parts": [MAP["parts"][0]], "links": []}
    again = await projects.save_map(SLUG, smaller, 1)
    assert (again["map"], again["version"]) == (smaller, 2)
    assert (await row(db))[:2] == (smaller, 2)


@pytest.mark.parametrize(
    ("the_map", "expected_version", "status", "named"),
    [
        (MAP | {"links": []}, 0, 409, ""),
        (MAP | {"links": []}, 2, 409, ""),
        ({"parts": [MAP["parts"][0]], "links": ["place > ghost"]}, 1, 422, "ghost"),
    ],
    ids=["the version moved", "a version from the future", "a link to no part"],
)
async def test_a_refused_save_writes_nothing(db, the_map, expected_version, status, named):
    await project()
    before = await row(db)
    with pytest.raises(MapError) as caught:
        await projects.save_map(SLUG, the_map, expected_version)
    assert caught.value.status == status
    assert named in str(caught.value)
    assert await row(db) == before


async def test_an_unknown_project_is_404_over_the_routes(db, http):
    assert (await http.get("/board/projects/ghost/map")).status_code == 404
    res = await http.put("/board/projects/ghost/map", json={"map": MAP, "expected_version": 0})
    assert res.status_code == 404


async def test_the_put_route_answers_like_the_get_route_and_409s_a_stale_save(db, http):
    await project(the_map=None)
    url = f"/board/projects/{SLUG}/map"
    put = await http.put(url, json={"map": MAP, "expected_version": 0})
    assert put.status_code == 200
    assert put.json() == (await http.get(url)).json()
    assert put.json()["version"] == 1
    stale = await http.put(url, json={"map": MAP, "expected_version": 0})
    assert stale.status_code == 409


@pytest.mark.parametrize(
    ("road", "plan", "used", "named"),
    [
        ("next-walks", "old-walks", "next-walks", None),
        (None, "old-walks", "old-walks", None),
        ("bare-walks", "old-walks", "old-walks", "bare-walks"),
        ("ghost-walks", "old-walks", "old-walks", "ghost-walks"),
        ("bare-walks", None, None, "bare-walks"),
        ("ghost-walks", None, None, "ghost-walks"),
        (None, "bare-walks", None, None),
        (None, None, None, None),
    ],
    ids=[
        "the map's road wins",
        "the project's plan without a road",
        "a road with no plan map falls back to the plan",
        "a road to no plan falls back to the plan",
        "a road with no plan map and no plan",
        "a road to no plan and no plan",
        "a plan with no plan map",
        "no plan at all",
    ],
)
async def test_the_road_comes_from_the_maps_road_or_the_projects_plan(db, road, plan, used, named):
    await plan_with_map("next-walks", [gate(status="next")])
    await plan_with_map("old-walks", [gate(status="next")])
    await plan_with_map("bare-walks", None)
    step = await project(the_map=MAP | ({"road": road} if road else {}), plan=plan)
    out = await read()
    assert out["road"]["plan"] == used
    assert [s["id"] for s in out["road"]["steps"]] == (["gate"] if used else [step])
    if named:
        assert any(named in problem for problem in out["problems"]), out["problems"]
    else:
        assert out["problems"] == []


async def test_a_parked_card_stays_off_the_road_and_the_cards(db):
    parked = await card(db, "Move the post", status="parked")
    live = await card(db, "Paint the post", status="shortlisted")
    stops = [gate(links=[parked]), {"id": "post", "lane": "main", "title": "The post"}]
    stops[1]["links"] = [parked, live]
    await plan_with_map("next-walks", stops)
    await project(the_map=MAP | {"road": "next-walks"})
    out = await read()
    got = {s["id"]: (s["cards"], s["done"], s["total"]) for s in out["road"]["steps"]}
    assert got == {"gate": ([], 0, 0), "post": ([live], 0, 1)}
    assert [c["id"] for c in out["cards"]] == [live]


@pytest.mark.parametrize(
    ("destination", "kept"),
    [
        ("another step of its project", "place"),
        ("another project", None),
        ("another project with the same part id", None),
        ("no project", None),
    ],
)
async def test_a_move_keeps_a_cards_part_only_inside_its_project(db, http, destination, kept):
    step = await project()
    boats = {"parts": [{"id": "boat", "name": "Boats", "what": "On the water"}], "links": []}
    targets = {
        "another step of its project": (
            await projects.create_workstream(SLUG, title="A second walk")
        )["id"],
        "another project": await project("river-map", boats),
        "another project with the same part id": await project("hill-map"),
        "no project": None,
    }
    item = (await http.post("/backlog", json=filing(step, part="place"))).json()["id"]
    res = await http.patch(f"/backlog/{item}", json={"workstream_id": targets[destination]})
    assert res.status_code == 200
    assert res.json()["part"] == kept
    assert await part_of(db, item) == kept


async def test_two_saves_at_once_let_exactly_one_through(db):
    await project()
    maps = [{"parts": [part], "links": []} for part in MAP["parts"]]
    results = await asyncio.gather(
        *(projects.save_map(SLUG, m, 1) for m in maps), return_exceptions=True
    )
    [lost] = [r for r in results if isinstance(r, BaseException)]
    assert isinstance(lost, MapError) and lost.status == 409, repr(lost)
    [won] = [r for r in results if not isinstance(r, BaseException)]
    assert (await row(db))[:2] == (won["map"], 2)


async def test_a_road_stop_reads_its_linked_cards_needs_and_part(db):
    linked = await card(db, "Paint the post", status="shortlisted")
    gone = await card(db, "Move the post", status="dismissed")
    await plan_with_map(
        "next-walks", [gate(links=[linked, gone], part="path", needs="pick a colour")]
    )
    await project(the_map=MAP | {"road": "next-walks"})
    out = await read()
    [step] = out["road"]["steps"]
    assert (step["status"], step["needs"], step["parts"]) == (
        "needs_me",
        "pick a colour",
        ["path"],
    )
    assert step["cards"] == [linked]
    assert [(c["id"], c["step"], c["part"]) for c in out["cards"]] == [(linked, "gate", "path")]


async def test_a_card_reads_stalled_from_when_it_last_moved(db):
    step = uuid.UUID(await project())
    now = datetime.now(UTC)
    ages = {"quiet": timedelta(days=8), "busy": timedelta(days=1)}
    ids = {}
    for name, age in ages.items():
        ids[name] = await card(db, f"{name} card", workstream_id=step, session_label=name)
        await db.execute(
            "INSERT INTO card_events (item_id, at, kind, actor)"
            " VALUES ($1, $2, 'started', 'pryce')",
            uuid.UUID(ids[name].removeprefix("item:")),
            now - age,
        )
    found = {c["id"]: c["status"] for c in (await read())["cards"]}
    assert found == {ids["quiet"]: "stalled", ids["busy"]: "in_flight"}


def filing(step: str | None, **fields) -> dict:
    body = {"type": "planned", "title": "Oil the gate hinges"} | fields
    return body | ({"workstream_id": step} if step else {})


async def part_of(db, item_id: str) -> str | None:
    return await db.fetchval("SELECT part FROM backlog_items WHERE id = $1", uuid.UUID(item_id))


async def test_a_card_is_filed_with_a_part_and_every_read_carries_it(db, http):
    step = await project()
    filed = await http.post("/backlog", json=filing(step, part="place"))
    assert filed.status_code == 201
    item = filed.json()["id"]
    assert filed.json()["part"] == "place"
    assert await part_of(db, item) == "place"
    assert (await http.get(f"/backlog/{item}")).json()["part"] == "place"
    assert (await http.get(f"/board/item:{item}")).json()["part"] == "place"
    [listed] = (await read())["cards"]
    assert listed["part"] == "place"


async def test_a_cards_part_is_set_changed_and_cleared_by_a_patch(db, http):
    step = await project()
    item = (await http.post("/backlog", json=filing(step))).json()["id"]
    assert await part_of(db, item) is None
    for part in ("place", "path", None):
        res = await http.patch(f"/backlog/{item}", json={"part": part})
        assert res.status_code == 200
        assert res.json()["part"] == part
        assert await part_of(db, item) == part


async def test_a_patch_that_says_nothing_about_part_keeps_it(db, http):
    step = await project()
    item = (await http.post("/backlog", json=filing(step, part="place"))).json()["id"]
    assert (await http.patch(f"/backlog/{item}", json={"effort": "S"})).status_code == 200
    assert await part_of(db, item) == "place"


async def test_an_unknown_part_is_422_listing_the_parts_and_writes_nothing(db, http):
    step = await project()
    filed = await http.post("/backlog", json=filing(step, part="ghost"))
    assert filed.status_code == 422
    assert all(pid in filed.json()["detail"] for pid in PART_IDS)
    assert await db.fetchval("SELECT count(*) FROM backlog_items") == 0

    item = (await http.post("/backlog", json=filing(step, part="place"))).json()["id"]
    res = await http.patch(f"/backlog/{item}", json={"part": "ghost"})
    assert res.status_code == 422
    assert all(pid in res.json()["detail"] for pid in PART_IDS)
    assert await part_of(db, item) == "place"


@pytest.mark.parametrize("on_a_project", [True, False], ids=["a project with no map", "no project"])
async def test_a_card_whose_project_has_no_map_takes_no_part(db, http, on_a_project):
    step = await project(the_map=None) if on_a_project else None
    filed = await http.post("/backlog", json=filing(step, part="place"))
    assert filed.status_code == 422
    assert await db.fetchval("SELECT count(*) FROM backlog_items") == 0

    item = (await http.post("/backlog", json=filing(step))).json()["id"]
    assert (await http.patch(f"/backlog/{item}", json={"part": "place"})).status_code == 422
    assert (await http.patch(f"/backlog/{item}", json={"part": None})).status_code == 200
    assert await part_of(db, item) is None


async def test_a_patch_that_moves_a_card_checks_the_part_against_its_new_project(db, http):
    step = await project()
    other_map = {"parts": [{"id": "boat", "name": "Boats", "what": "On the water"}], "links": []}
    other = await project("river-map", other_map)
    item = (await http.post("/backlog", json=filing(step))).json()["id"]

    wrong = await http.patch(f"/backlog/{item}", json={"workstream_id": other, "part": "place"})
    assert wrong.status_code == 422
    assert "boat" in wrong.json()["detail"]

    right = await http.patch(f"/backlog/{item}", json={"workstream_id": other, "part": "boat"})
    assert right.status_code == 200
    assert await part_of(db, item) == "boat"
