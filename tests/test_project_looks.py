"""`moved` (its `look` is one value of `looks.read`), the look route, the map and list answers."""

import json
import re
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi.encoders import jsonable_encoder

from app import db
from app.board import live, project_map, projects, rollup, service
from app.config import settings
from app.main import app
from tests.test_comment_routes import NoRows
from tests.test_project_map import NOW, card, cid, day, road_plan, stop, wid, ws
from tests.waits_world import DAY, HOUR, World, uid

MIGRATIONS = Path(__file__).parent.parent / "app" / "migrations"
KEY = "s3cret-key"
SINCE = NOW - timedelta(days=2)
BEFORE = NOW - timedelta(days=4)
AFTER = NOW - timedelta(days=1)


def drawn(*ids: str) -> dict:
    parts = [{"id": p, "name": p.title(), "what": "Somewhere"} for p in ids]
    return {"parts": parts, "links": []}


def a_look(**over) -> dict:
    return {
        "since": SINCE,
        "looked_at": NOW - timedelta(minutes=1),
        "opened": [],
        "parts": ["place"],
    } | over


def turns(moves: dict[int, datetime]) -> dict:
    """`turned` keyed as `last_moves` fills it and as the cards name themselves."""
    by_uuid = {uuid.UUID(int=n): at for n, at in moves.items()}
    return by_uuid | {cid(n): at for n, at in moves.items()}


def moved(body: dict, moves: dict[int, datetime] | None = None, **look) -> dict | None:
    from app.board import looks

    return jsonable_encoder(looks.moved(a_look(**look), body, turns(moves or {}), NOW))


def a_body(*cards, streams=None, parts=("place",), plan=None) -> dict:
    """The map's body as `get_map` holds it, dates not yet turned into text."""
    row = {
        "id": uuid.UUID(int=500),
        "slug": "trail-map",
        "title": "Trail map",
        "summary": "",
        "plan": None,
        "map": drawn(*parts) if parts else None,
        "map_version": 1 if parts else 0,
        "map_saved_at": BEFORE if parts else None,
    }
    by_ws: dict[str, list[dict]] = {}
    for one in cards:
        if one["workstream_id"]:
            by_ws.setdefault(one["workstream_id"], []).append(one)
    rows = rollup.workstreams([ws(1)] if streams is None else list(streams), by_ws)
    return project_map.build(row, list(cards), rows, plan, NOW)


def test_migration_066_creates_the_looks_table_idempotently():
    [path] = MIGRATIONS.glob("066_*.sql")
    assert path.name == "066_project_looks.sql"
    sql = re.sub(r"--[^\n]*", "", path.read_text(encoding="utf-8"))
    text = " ".join(sql.split()).lower()
    assert "create table if not exists project_looks" in text
    for column in ("project_id", "since", "looked_at", "opened", "parts"):
        assert column in text


def test_moved_names_the_cards_that_moved_after_since_by_status():
    body = a_body(
        card(1, "done", ws=1, done_at=AFTER),
        card(2, "done", ws=1, done_at=BEFORE),
        card(3, "needs_me", ws=1),
        card(4, "needs_me", ws=1),
        card(5, "doing", ws=1),
        card(6, "doing", ws=1),
        card(7, "next", ws=1),
    )
    found = moved(body, {2: AFTER, 3: AFTER, 4: BEFORE, 5: AFTER, 6: BEFORE, 7: AFTER})
    assert sorted(found["cards"]) == [cid(1), cid(3), cid(5)]


@pytest.mark.parametrize("stage", ["needs_me", "doing"])
def test_a_session_heartbeat_counts_for_nothing(stage):
    body = a_body(card(1, stage, ws=1, moved_at=AFTER))
    assert moved(body, {1: BEFORE}) is None


def test_a_card_with_no_move_but_a_heartbeat_has_not_moved():
    body = a_body(card(1, "needs_me", ws=1, moved_at=AFTER))
    assert moved(body) is None


def test_a_done_card_is_dated_by_when_it_was_finished():
    body = a_body(card(1, "done", ws=1, done_at=AFTER))
    assert moved(body)["cards"] == [cid(1)]


def test_a_stalled_card_is_not_one_of_the_cards():
    ten_days = NOW - timedelta(days=10)
    body = a_body(card(1, "doing", ws=1, moved_at=ten_days))
    assert body["cards"][0]["status"] == "stalled"
    assert moved(body, {1: ten_days}, since=NOW - timedelta(days=30)) is None


def test_only_a_card_the_answer_lists_can_have_moved():
    body = a_body(card(1, "needs_me", ws=1))
    assert moved(body, {1: AFTER, 2: AFTER})["cards"] == [cid(1)]


def test_moved_carries_since_the_four_lists_and_what_was_opened():
    body = a_body(card(1, "needs_me", ws=1))
    opened = ["part:place", f"card:{cid(1)}"]
    found = moved(body, {1: AFTER}, opened=opened)
    assert set(found) == {"since", "cards", "steps", "parts", "opened"}
    assert datetime.fromisoformat(found["since"]) == SINCE
    assert (found["cards"], found["steps"], found["parts"]) == ([cid(1)], [wid(1)], [])
    assert found["opened"] == opened


def test_moved_is_null_while_since_is_null():
    body = a_body(card(1, "needs_me", ws=1), card(2, "done", ws=1, done_at=AFTER))
    assert moved(body, {1: AFTER}, since=None, parts=[]) is None


@pytest.mark.parametrize("opened", [[], ["part:place"]], ids=["nothing_opened", "opened"])
def test_moved_is_null_when_nothing_moved(opened):
    body = a_body(card(1, "needs_me", ws=1), card(2, "done", ws=1, done_at=BEFORE))
    assert moved(body, {1: BEFORE}, opened=opened) is None


STALE = NOW - timedelta(days=10)


@pytest.mark.parametrize(
    ("cards", "moves", "new"),
    [
        ([("needs_me", {})], {1: AFTER}, True),
        ([("doing", {})], {1: AFTER}, True),
        ([("needs_me", {}), ("needs_me", {})], {1: AFTER, 2: AFTER}, True),
        ([("doing", {}), ("next", {}), ("done", {"done_at": BEFORE})], {1: AFTER}, True),
        ([("needs_me", {}), ("needs_me", {})], {1: AFTER, 2: BEFORE}, False),
        ([("needs_me", {}), ("doing", {})], {1: AFTER, 2: BEFORE}, False),
        ([("doing", {}), ("doing", {"moved_at": STALE})], {1: AFTER, 2: STALE}, False),
        ([("next", {})], {1: AFTER}, False),
    ],
    ids=[
        "needs_me",
        "in_flight",
        "both_new",
        "beside_quiet_cards",
        "needed_him_already",
        "in_flight_already",
        "a_stalled_card_kept_it_in_flight",
        "neither",
    ],
)
def test_an_open_step_is_marked_only_when_moved_cards_alone_put_it_where_it_is(cards, moves, new):
    body = a_body(*(card(n, stage, ws=1, **more) for n, (stage, more) in enumerate(cards, 1)))
    found = moved(body, moves)
    assert (found["steps"] if found else []) == ([wid(1)] if new else [])


def test_a_road_stop_is_marked_when_its_new_card_is_why_it_needs_him():
    cards = [card(1, "needs_me")]
    plan = road_plan([stop("gate", "main", 1)], cards=cards)
    body = a_body(*cards, streams=[], plan=plan)
    assert moved(body, {1: AFTER})["steps"] == ["gate"]


@pytest.mark.parametrize(
    "fields",
    [{"needs": "Choose a colour"}, {"status": "in_flight"}],
    ids=["it_asks_for_something", "the_map_says_so"],
)
def test_a_road_stop_its_cards_did_not_move_is_not_marked(fields):
    plan = road_plan([stop("gate", **fields)])
    body = a_body(card(1, "needs_me", ws=1), plan=plan)
    found = moved(body, {1: AFTER})
    assert found is None or found["steps"] == []


def test_a_stop_that_already_asked_is_not_marked_for_a_new_card():
    cards = [card(1, "doing")]
    plan = road_plan([stop("gate", "main", 1, needs="Choose a colour")], cards=cards)
    body = a_body(*cards, streams=[], plan=plan)
    found = moved(body, {1: AFTER})
    assert (found["cards"], found["steps"]) == ([cid(1)], [])


@pytest.mark.parametrize(
    ("finished", "new"),
    [(day(12, 28), True), (day(12, 25), False)],
    ids=["after_since", "before_since"],
)
def test_a_finished_step_is_marked_by_its_date(finished, new):
    body = a_body(card(1, "done", ws=1, done_at=finished), streams=[ws(1, "done")])
    assert [p["id"] for p in body["past"]] == [wid(1)]
    found = moved(body)
    assert (found["steps"] if found else []) == ([wid(1)] if new else [])


def test_a_finished_step_with_no_date_is_not_marked():
    body = a_body(card(1, "needs_me", ws=1))
    body["past"] = [{"id": "huts", "title": "Huts", "date": None, "cards": []}]
    assert "huts" not in moved(body, {1: AFTER})["steps"]


def test_a_new_part_is_one_the_look_does_not_hold():
    body = a_body(parts=("place", "shop", "gate"), streams=[])
    found = moved(body, parts=["place", "gate", "gone"])
    assert (found["cards"], found["steps"], found["parts"]) == ([], [], ["shop"])


def test_a_project_without_a_map_has_no_new_parts():
    body = a_body(card(1, "needs_me", ws=1), parts=())
    assert moved(body, {1: AFTER}, parts=["place"])["parts"] == []


class LookWorld(World):
    """The faked board with `project_looks` rows, the moves and every statement said to it."""

    def __init__(self, monkeypatch) -> None:
        super().__init__(monkeypatch)
        self.looks: list[dict] = []
        self.said: list[str] = []
        self.turned: dict[uuid.UUID, datetime] = {}
        self.heard: dict[uuid.UUID, datetime] = {}
        monkeypatch.setattr(service.store, "last_moves", self._last_moves)

    async def _last_moves(self, turned: dict | None = None) -> dict:
        if turned is not None:
            turned.update(self.turned)
        return self.turned | self.heard

    async def fetch(self, sql, *args):
        self.said.append(" ".join(sql.split()))
        if "project_looks" in sql:
            return [dict(r) for r in self.looks]
        return await super().fetch(sql, *args)

    async def fetchrow(self, sql, *args):
        self.said.append(" ".join(sql.split()))
        if "project_looks" in sql:
            return next((dict(r) for r in self.looks if r["project_id"] in args), None)
        return await super().fetchrow(sql, *args)

    async def fetchval(self, sql, *args):
        self.said.append(" ".join(sql.split()))
        return await super().fetchval(sql, *args)

    async def execute(self, sql, *args):
        self.said.append(" ".join(sql.split()))
        return "UPDATE 0"

    def looked(self, slug, *, since=3 * DAY, looked=2 * DAY, opened=(), parts=("place",)):
        self.looks.append(
            {
                "project_id": uid(f"project:{slug}"),
                "since": None if since is None else self.now - since,
                "looked_at": self.now - looked,
                "opened": json.dumps(list(opened)),
                "parts": json.dumps(list(parts)),
            }
        )

    def move(self, key, ago) -> None:
        self.turned[uid(key)] = self.now - ago

    def read_looks(self) -> list[str]:
        return [s for s in self.said if "project_looks" in s]


@pytest.fixture
def world(monkeypatch) -> LookWorld:
    return LookWorld(monkeypatch)


async def mapped_moved(world: LookWorld, slug: str = "garden") -> dict | None:
    return (await world.mapped(slug))["moved"]


async def listed_moved(slug: str = "garden") -> dict | None:
    [found] = [p for p in await projects.list_projects() if p["slug"] == slug]
    return jsonable_encoder(found["moved"])


def three_moved(world: LookWorld, step: str) -> set[str]:
    """A done, a waiting and a built card, each moved a day ago."""
    cards = {
        world.card("dug", step, status="done", decided_at=world.now - DAY),
        world.merge("merge", step),
        world.card("built", step, session_label="work"),
    }
    for key in ("dug", "merge", "built"):
        world.move(key, DAY)
    return cards


async def test_the_map_names_what_moved_since_the_visit_began(world):
    step = world.project("garden", parts=["place", "shop"])
    cards = three_moved(world, step)
    world.hand("quiet", step)
    world.move("quiet", 5 * DAY)
    world.card("heard", step, session_label="work")
    world.move("heard", 5 * DAY)
    world.heard[uid("heard")] = world.now - HOUR
    world.looked("garden", since=2 * DAY, looked=HOUR, opened=["part:place"])
    found = await mapped_moved(world)
    assert datetime.fromisoformat(found["since"]) == world.now - 2 * DAY
    assert set(found["cards"]) == cards
    assert found["parts"] == ["shop"]
    assert found["opened"] == ["part:place"]


async def test_the_map_marks_the_step_whose_new_card_needs_him(world):
    step = world.project("garden", parts=["place"])
    world.merge("merge", step)
    world.move("merge", HOUR)
    world.looked("garden")
    assert (await mapped_moved(world))["steps"] == [step]


@pytest.mark.parametrize("visit", ["never", "first", "nothing_moved"])
async def test_the_maps_moved_is_null(world, visit):
    step = world.project("garden", parts=["place"])
    world.merge("merge", step)
    world.move("merge", 5 * DAY if visit == "nothing_moved" else HOUR)
    if visit != "never":
        world.looked("garden", since=None if visit == "first" else 3 * DAY)
    body = await world.mapped("garden")
    assert "moved" in body and body["moved"] is None


async def test_reading_the_map_or_the_list_is_not_a_look(world):
    world.project("garden", parts=["place"])
    world.looked("garden")
    await world.mapped("garden")
    await projects.list_projects()
    said = world.read_looks()
    assert said
    assert not [s for s in said if re.search(r"\b(INSERT|UPDATE|DELETE)\b", s)]


async def test_the_list_counts_the_cards_moved_since_the_last_look(world):
    step = world.project("garden", parts=["place"])
    three_moved(world, step)
    world.merge("seen", step)
    world.move("seen", 3 * DAY)
    world.looked("garden", since=5 * DAY, looked=2 * DAY)
    found = await listed_moved()
    assert set(found) == {"since", "count"}
    assert found["count"] == 3
    assert datetime.fromisoformat(found["since"]) == world.now - 2 * DAY


async def test_the_list_counts_neither_a_heartbeat_nor_a_next_card(world):
    step = world.project("garden")
    world.card("built", step, session_label="work")
    world.move("built", 3 * DAY)
    world.heard[uid("built")] = world.now - HOUR
    world.card("ready", step)
    world.move("ready", HOUR)
    world.merge("merge", step)
    world.move("merge", HOUR)
    world.looked("garden")
    assert (await listed_moved())["count"] == 1


async def test_the_list_counts_each_projects_own_cards(world):
    garden, orchard = world.project("garden"), world.project("orchard")
    shed = world.project("shed")
    for key, step in (("one", garden), ("two", orchard), ("three", orchard), ("four", shed)):
        world.merge(key, step)
        world.move(key, HOUR)
    world.looked("garden")
    world.looked("orchard")
    found = {p["slug"]: p["moved"] for p in await projects.list_projects()}
    assert {slug: m and m["count"] for slug, m in found.items()} == {
        "garden": 1,
        "orchard": 2,
        "shed": None,
    }


async def test_a_count_of_nothing_is_null(world):
    step = world.project("garden")
    world.merge("merge", step)
    world.move("merge", 3 * DAY)
    world.looked("garden")
    assert await listed_moved() is None


async def test_a_first_look_still_counts_what_moved_after_it(world):
    step = world.project("garden")
    world.merge("merge", step)
    world.move("merge", HOUR)
    world.looked("garden", since=None)
    assert (await listed_moved())["count"] == 1


async def test_the_list_reads_every_look_in_one_query(world):
    for slug in ("garden", "orchard", "shed"):
        world.project(slug)
        world.looked(slug)
    await projects.list_projects()
    assert len(world.read_looks()) == 1


@pytest.mark.parametrize("read", [projects.board, live.summary], ids=["board", "live"])
async def test_the_board_and_the_live_feed_do_not_read_looks(world, read):
    step = world.project("garden")
    world.merge("merge", step)
    world.looked("garden")
    found = await read()
    assert found.get("degraded", []) == []
    assert world.read_looks() == []
    await projects.list_projects()
    assert world.read_looks()


LOOK = "/board/projects/trail-map/look"


@pytest_asyncio.fixture
async def api(monkeypatch):
    """The real app, keyed, over an empty database."""
    monkeypatch.setattr(settings, "api_key", KEY)
    monkeypatch.setattr(db, "_pool", NoRows())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", headers={"X-API-Key": KEY}
    ) as client:
        yield client


@pytest.fixture
def look(monkeypatch) -> AsyncMock:
    from app.board import looks

    mock = AsyncMock(return_value=None)
    monkeypatch.setattr(looks, "look", mock)
    return mock


def sent(mock: AsyncMock) -> tuple:
    mock.assert_awaited_once()
    args, kwargs = mock.await_args
    found = dict(zip(("slug", "opened"), args, strict=False)) | kwargs
    return found["slug"], found.get("opened")


@pytest.mark.parametrize("headers", [{"X-API-Key": ""}, {"X-API-Key": "wrong"}])
async def test_the_look_route_needs_the_key(api, headers):
    res = await api.post(LOOK, json={}, headers=headers)
    assert res.status_code == 401


async def test_a_look_at_a_project_that_does_not_exist_is_a_404(api):
    res = await api.post("/board/projects/ghost/look", json={})
    assert res.status_code == 404
    assert "ghost" in res.json()["detail"]


async def test_a_look_answers_204_with_no_body(api, look):
    res = await api.post(LOOK, json={})
    assert (res.status_code, res.content) == (204, b"")
    assert sent(look) == ("trail-map", None)


@pytest.mark.parametrize(
    "ref",
    [
        "part:place",
        f"item:{uuid.UUID(int=1)}",
        f"card:item:{uuid.UUID(int=1)}",
        "part:" + "a" * 115,
    ],
    ids=["part", "card_id", "kind_and_card_id", "120_characters"],
)
async def test_a_look_passes_on_what_was_opened(api, look, ref):
    res = await api.post(LOOK, json={"opened": ref})
    assert res.status_code == 204
    assert sent(look) == ("trail-map", ref)


@pytest.mark.parametrize(
    "ref",
    ["", "place", ":place", "part:", "part:" + "a" * 116, 5, ["part:place"]],
    ids=["empty", "no_kind", "blank_kind", "blank_id", "121_characters", "number", "list"],
)
async def test_a_bad_ref_is_a_422_and_no_look(api, look, ref):
    res = await api.post(LOOK, json={"opened": ref})
    assert res.status_code == 422
    look.assert_not_awaited()


async def test_looking_at_an_unknown_project_raises(monkeypatch):
    from app.board import looks

    monkeypatch.setattr(db, "_pool", NoRows())
    with pytest.raises(projects.ProjectError, match="ghost"):
        await looks.look("ghost")
