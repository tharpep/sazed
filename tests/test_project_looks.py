"""The last visit without Postgres: the stored page, the map's and the list's `moved`, the route."""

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
from app.board import live, projects, service, tools
from app.config import settings
from app.main import app
from tests.test_comment_routes import NoRows
from tests.waits_world import DAY, HOUR, REPO, World, item_id, stop, uid

MIGRATIONS = Path(__file__).parent.parent / "app" / "migrations"
KEY = "s3cret-key"
QUIET = 10 * DAY


def page_of(body: dict) -> dict:
    """The page a look stores, read off the map's body."""
    return {
        "cards": {c["id"]: c["status"] for c in body["cards"]},
        "asks": {w["card_id"]: w["kind"] for w in body["waits"] if w["card_id"]},
        "steps": {
            s["id"]: "next" if s["later"] and s["status"] == "needs_me" else s["status"]
            for s in body["road"]["steps"]
        },
        "past": sorted(p["id"] for p in body["past"]),
        "parts": sorted(p["id"] for p in body["map"]["parts"]) if body["map"] else [],
    }


def a_page(cards=None, steps=None, past=(), parts=("place",), asks=None) -> dict:
    return {
        "cards": cards or {},
        "asks": asks or {},
        "steps": steps or {},
        "past": list(past),
        "parts": list(parts),
    }


def test_migration_066_creates_the_looks_table_idempotently():
    [path] = MIGRATIONS.glob("066_*.sql")
    assert path.name == "066_project_looks.sql"
    sql = re.sub(r"--[^\n]*", "", path.read_text(encoding="utf-8"))
    text = " ".join(sql.split()).lower()
    assert "create table if not exists project_looks" in text
    for column in (
        "project_id uuid",
        "since timestamptz",
        "looked_at timestamptz not null",
        "opened jsonb",
        "before jsonb",
        "seen jsonb not null",
    ):
        assert re.search(rf"\b{column}\b", text), column
    assert not re.search(r"\bparts jsonb\b", text)


class LookWorld(World):
    """The faked board with `project_looks` rows, the cards' moves and what was said to it."""

    def __init__(self, monkeypatch) -> None:
        super().__init__(monkeypatch)
        self.looks: dict[str, dict] = {}
        self.said: list[tuple[str, tuple]] = []
        self.moves: dict[uuid.UUID, datetime] = {}
        monkeypatch.setattr(service.store, "last_moves", self._last_moves)

    async def _last_moves(self, turned: dict | None = None) -> dict:
        return dict(self.moves)

    def _heard(self, sql: str, args: tuple) -> None:
        self.said.append((" ".join(sql.split()), args))

    def _written(self) -> dict:
        """What the upsert gives back: the one row set up, else a first visit's."""
        if len(self.looks) == 1:
            return dict(next(iter(self.looks.values())))
        return {
            "project_id": uid("project:garden"),
            "since": None,
            "looked_at": self.now,
            "opened": "[]",
            "before": None,
            "seen": json.dumps(a_page()),
        }

    async def fetch(self, sql, *args):
        self._heard(sql, args)
        if "project_looks" in sql:
            return [dict(r) for r in self.looks.values()]
        return await super().fetch(sql, *args)

    async def fetchrow(self, sql, *args):
        self._heard(sql, args)
        if "project_looks" not in sql:
            return await super().fetchrow(sql, *args)
        if not sql.lstrip().upper().startswith("SELECT"):
            return self._written()
        return next((dict(r) for r in self.looks.values() if r["project_id"] in args), None)

    async def fetchval(self, sql, *args):
        self._heard(sql, args)
        if "project_looks" in sql:
            return uid("project:garden")
        if "FROM projects" in sql:
            return next((p["id"] for p in self.projects if p["slug"] in args), None)
        return await super().fetchval(sql, *args)

    async def execute(self, sql, *args):
        self._heard(sql, args)
        return "INSERT 0 1"

    def was(
        self, page: dict, slug="garden", *, seen=None, first=False, looked=2 * DAY, opened=()
    ) -> None:
        """A look row: `page` is what the visit before this one left."""
        self.looks[slug] = {
            "project_id": uid(f"project:{slug}"),
            "since": None if first else self.now - 3 * DAY,
            "looked_at": self.now - looked,
            "opened": json.dumps(list(opened)),
            "before": None if first else json.dumps(page),
            "seen": json.dumps(page if seen is None else seen),
        }

    async def page(self, slug="garden") -> dict:
        return page_of(await self.mapped(slug))

    async def moved(self, slug="garden") -> dict | None:
        return (await self.mapped(slug))["moved"]

    def row(self, key) -> dict:
        return next(r for r in self.items if r["id"] == uid(key))

    def finish(self, key) -> None:
        self.row(key).update(status="done", decided_at=self.now, session_label=None)

    def start(self, key) -> None:
        self.row(key).update(status="shortlisted", decided_at=None, session_label="work")

    def close_step(self, sid: str) -> None:
        next(s for s in self.steps if str(s["id"]) == sid)["state"] = "done"

    def redraw(self, *parts) -> None:
        drawn = [{"id": p, "name": p.title(), "what": "Somewhere"} for p in parts]
        self.projects[0]["map"] = json.dumps({"parts": drawn, "links": []})

    def card_as(self, status: str, key: str, step: str) -> str:
        if status == "needs_me":
            return self.merge(key, step)
        built = {"session_label": "work"} if status == "in_flight" else {}
        done = {"status": "done", "decided_at": self.now - HOUR} if status == "done" else {}
        return self.card(key, step, **built, **done)

    def stored(self) -> list[dict]:
        """Every page handed to a write of `project_looks`."""
        found = []
        for sql, args in self.said:
            if "project_looks" not in sql or "INSERT" not in sql.upper():
                continue
            for arg in args:
                if isinstance(arg, str) and arg.startswith("{"):
                    value = json.loads(arg)
                    if "cards" in value:
                        found.append(value)
        return found

    def looks_said(self) -> list[str]:
        return [sql for sql, _ in self.said if "project_looks" in sql]


@pytest.fixture
def world(monkeypatch) -> LookWorld:
    return LookWorld(monkeypatch)


@pytest.fixture
def step(world) -> str:
    return world.project("garden", parts=["place"])


async def test_a_look_stores_the_page_the_map_shows(world, step):
    from app.board import looks

    world.card_as("in_flight", "built", step)
    world.card_as("needs_me", "merge", step)
    past = world.step("garden", state="done")
    world.card_as("done", "dug", past)
    shown = await world.page()
    assert len(shown["cards"]) == 3 and shown["past"] == [past]
    await looks.look("garden", "loose")
    [page, *_] = world.stored()
    assert set(page) == {"cards", "asks", "steps", "past", "parts"}
    assert page | {"past": sorted(page["past"]), "parts": sorted(page["parts"])} == shown


async def test_a_first_look_returns_nothing_moved(world, step):
    from app.board import looks

    world.card_as("needs_me", "merge", step)
    assert await looks.look("garden") is None


async def test_a_look_returns_what_the_map_would_now_give(world, step):
    from app.board import looks

    card = world.card_as("needs_me", "merge", step)
    world.was(a_page(), looked=timedelta(0), opened=["loose"])
    found = jsonable_encoder(await looks.look("garden", "loose"))
    assert found["cards"] == [card]
    assert found == await world.moved()


@pytest.mark.parametrize("visit", ["never", "first"])
async def test_the_map_has_no_moved_before_a_second_visit(world, step, visit):
    world.card_as("needs_me", "merge", step)
    if visit == "first":
        world.was(a_page(), first=True)
    body = await world.mapped("garden")
    assert "moved" in body and body["moved"] is None


async def test_a_second_visit_where_nothing_changed_says_so(world, step):
    for status in ("done", "needs_me", "in_flight", "next"):
        world.card_as(status, status, step)
    past = world.step("garden", state="done")
    world.card_as("done", "dug", past)
    world.was(await world.page(), opened=["loose", "part:place"])
    found = await world.moved()
    assert set(found) == {"since", "cards", "steps", "parts", "opened"}
    assert datetime.fromisoformat(found["since"]) == world.now - 3 * DAY
    assert (found["cards"], found["steps"], found["parts"]) == ([], [], [])
    assert found["opened"] == ["loose", "part:place"]


async def test_checks_going_green_marks_the_card(world, step):
    card = world.merge("green", step, checks="running")
    before = await world.page()
    assert before["cards"] == {card: "in_flight"}
    world.was(before)
    world.snaps[(REPO, 1)]["checks"]["state"] = "passing"
    found = await world.moved()
    assert (found["cards"], found["steps"]) == ([card], [])


async def test_a_reopened_card_is_marked(world, step):
    card = world.card_as("done", "dug", step)
    world.was(await world.page())
    world.start("dug")
    found = await world.moved()
    assert (found["cards"], found["steps"]) == ([card], [step])


async def test_a_card_linked_by_hand_is_marked(world, step):
    card = world.card("ready", step)
    world.was(await world.page())
    world.row("ready")["session_label"] = "work"
    found = await world.moved()
    assert (found["cards"], found["steps"]) == ([card], [step])


async def test_a_step_whose_one_card_finished_as_another_started_is_not_marked(world, step):
    first = world.card_as("in_flight", "first", step)
    second = world.card("second", step)
    world.was(await world.page())
    world.finish("first")
    world.start("second")
    found = await world.moved()
    assert sorted(found["cards"]) == sorted([first, second])
    assert found["steps"] == []


@pytest.mark.parametrize(
    ("now", "then", "new"),
    [
        ("done", None, True),
        ("done", "next", True),
        ("done", "needs_me", True),
        ("done", "in_flight", True),
        ("done", "done", False),
        ("needs_me", None, True),
        ("needs_me", "in_flight", True),
        ("needs_me", "done", True),
        ("needs_me", "needs_me", False),
        ("in_flight", None, True),
        ("in_flight", "next", True),
        ("in_flight", "stalled", True),
        ("in_flight", "done", True),
        ("in_flight", "in_flight", False),
        ("next", None, False),
        ("next", "done", False),
        ("next", "in_flight", False),
    ],
)
async def test_a_card_moved_when_its_status_is_not_the_one_it_had(world, step, now, then, new):
    card = world.card_as(now, "one", step)
    world.was(a_page(cards={card: then} if then else {}))
    assert (await world.moved())["cards"] == ([card] if new else [])


@pytest.mark.parametrize(
    ("now", "then", "new"),
    [
        ("needs_me", "next", True),
        ("needs_me", "planned", True),
        ("needs_me", None, True),
        ("in_flight", "blocked", True),
        ("in_flight", None, True),
        ("needs_me", "needs_me", False),
        ("needs_me", "in_flight", False),
        ("in_flight", "needs_me", False),
        ("in_flight", "in_flight", False),
        ("next", "in_flight", False),
        ("next", None, False),
    ],
)
async def test_an_open_step_is_marked_when_it_was_neither_waiting_nor_working(
    world, step, now, then, new
):
    world.card_as(now, "one", step)
    assert (await world.page())["steps"] == {step: now}
    world.was(a_page(steps={step: then} if then else {}))
    assert (await world.moved())["steps"] == ([step] if new else [])


async def test_a_road_stop_that_now_asks_for_something_is_marked(world):
    world.project("garden", road="garden-road")
    world.road("garden-road", stop("gate"))
    before = await world.page()
    assert before["steps"]["gate"] not in ("needs_me", "in_flight")
    world.was(before)
    world.road("garden-road", stop("gate", needs="Choose a colour"))
    assert (await world.moved())["steps"] == ["gate"]


async def test_a_stop_that_asks_is_marked_when_its_turn_comes(world):
    world.project("garden", road="garden-road")
    first, asks = stop("dig"), stop("gate", needs="Choose a colour")
    world.road("garden-road", first, asks, edges=[("dig", "gate")])
    world.was(await world.page())
    assert (await world.moved())["steps"] == []
    world.road("garden-road", stop("dig", status="done"), asks, edges=[("dig", "gate")])
    assert (await world.moved())["steps"] == ["gate"]


async def test_a_stop_added_before_its_turn_is_not_marked(world):
    world.project("garden", road="garden-road")
    world.road("garden-road", stop("dig"))
    world.was(await world.page())
    asks = stop("gate", needs="Choose a colour")
    world.road("garden-road", stop("dig"), asks, edges=[("dig", "gate")])
    assert (await world.moved())["steps"] == []


@pytest.mark.parametrize("changed", [False, True], ids=["same_card", "card_changed"])
async def test_a_step_the_road_did_not_have_is_marked_only_with_a_changed_card(
    world, step, changed
):
    card = world.card_as("in_flight", "built", step)
    then = {card: "next" if changed else "in_flight"}
    world.was(a_page(cards=then, steps={"another-lane": "in_flight"}))
    assert (await world.moved())["steps"] == ([step] if changed else [])


@pytest.mark.parametrize(
    ("then", "new"), [("answer", True), ("merge", False), (None, False)], ids=str
)
async def test_a_card_that_now_wants_something_else_is_marked(world, step, http, then, new):
    card = world.merge("one", step)
    asks = {card: then} if then else {}
    world.was(a_page(cards={card: "needs_me"}, asks=asks))
    assert (await world.moved())["cards"] == ([card] if new else [])
    found = (await listed(http))["garden"]
    assert (found["count"] if found else 0) == int(new)


@pytest.mark.parametrize("already", [False, True], ids=["finished_since", "finished_already"])
async def test_a_finished_step_is_marked_once(world, step, already):
    world.card_as("done", "dug", step)
    if already:
        world.close_step(step)
    world.was(await world.page())
    world.close_step(step)
    found = await world.moved()
    assert (found["cards"], found["steps"]) == ([], [] if already else [step])


async def test_a_new_part_is_one_the_last_visit_did_not_have(world, step):
    world.redraw("place", "old")
    world.was(await world.page())
    world.redraw("place", "shop")
    assert (await world.moved())["parts"] == ["shop"]


async def test_a_project_without_a_map_has_no_new_parts(world):
    step = world.project("garden")
    card = world.card_as("needs_me", "merge", step)
    world.was(a_page())
    found = await world.moved()
    assert (found["cards"], found["parts"]) == ([card], [])


async def test_a_stalled_card_heard_from_again_has_moved(world, step):
    card = world.card_as("in_flight", "built", step)
    world.moves[uid("built")] = world.now - QUIET
    before = await world.page()
    assert before["cards"] == {card: "stalled"}
    world.was(before)
    world.moves[uid("built")] = world.now - HOUR
    found = await world.moved()
    assert (found["cards"], found["steps"]) == ([card], [])


async def test_a_card_that_goes_quiet_has_not_moved(world, step):
    card = world.card_as("in_flight", "built", step)
    world.was(await world.page())
    world.moves[uid("built")] = world.now - QUIET
    assert (await world.page())["cards"] == {card: "stalled"}
    assert (await world.moved())["cards"] == []


async def test_the_map_compares_with_before_and_not_with_seen(world, step):
    card = world.card("ready", step)
    before = await world.page()
    world.start("ready")
    world.was(before, seen=await world.page())
    assert (await world.moved())["cards"] == [card]


async def test_reading_the_map_or_the_list_is_not_a_look(world, step, http):
    world.was(a_page())
    await world.mapped("garden")
    await listed(http)
    said = world.looks_said()
    assert said
    assert not [s for s in said if re.search(r"\b(INSERT|UPDATE|DELETE)\b", s)]


@pytest_asyncio.fixture
async def http(monkeypatch):
    monkeypatch.setattr(settings, "api_key", "")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def listed(http) -> dict[str, dict | None]:
    res = await http.get("/board/projects")
    assert res.status_code == 200
    return {p["slug"]: p["moved"] for p in res.json()["projects"]}


async def test_the_list_counts_the_cards_that_changed_since_the_last_look(world, step, http):
    for status, key in (("done", "dug"), ("needs_me", "merge"), ("in_flight", "built")):
        world.card_as(status, key, step)
    seen_card = world.card_as("needs_me", "seen", step)
    world.card("ready", step)
    world.was(a_page(), seen=a_page(cards={seen_card: "needs_me", item_id("dug"): "in_flight"}))
    found = (await listed(http))["garden"]
    assert set(found) == {"since", "count"}
    assert found["count"] == 3
    assert datetime.fromisoformat(found["since"]) == world.now - 2 * DAY


@pytest.mark.parametrize("drawn", [{}, {"parts": ["place"]}], ids=["no_map", "map"])
async def test_the_list_counts_the_cards_the_road_borrows(world, http, drawn):
    orchard = world.project("orchard")
    garden = world.project("garden", road="garden-road", **drawn)
    lent = world.card_as("done", "lent", orchard)
    own = world.card_as("needs_me", "own", garden)
    world.card_as("done", "elsewhere", orchard)
    world.road("garden-road", stop("dig", lent, own), stop("gate", lent))
    world.was(a_page(), "garden")
    assert (await listed(http))["garden"]["count"] == 2
    assert sorted((await world.moved())["cards"]) == sorted([lent, own])


@pytest.mark.parametrize("more", [13, 14], ids=["stops", "lanes"])
async def test_the_list_and_the_page_agree_on_a_long_road(world, http, more):
    orchard = world.project("orchard")
    world.project("garden", road="garden-road")
    lent = [world.card_as("in_flight", "open", orchard)]
    lent += [world.card_as("done", key, orchard) for key in ("shut", "past", "cut")]
    world.road(
        "garden-road",
        stop("dig", lent[0]),
        stop("gate", lent[1], status="done"),
        stop("pond", lent[2], status="done", lane="over"),
        stop("wall", lent[3], status="dropped", lane="never"),
        *(stop(f"bed-{n}") for n in range(more)),
    )
    world.roads["garden-road"]["lanes"] += [{"id": i, "name": i} for i in ("over", "never")]
    world.was(a_page(), "garden")
    shown = (await world.moved())["cards"]
    assert sorted(shown) == sorted(lent[:1] if more == 13 else lent[:3])
    assert (await listed(http))["garden"]["count"] == len(shown)


async def test_the_list_counts_against_seen_and_not_before(world, step, http):
    world.card_as("needs_me", "merge", step)
    world.was(a_page(), seen=await world.page())
    assert await listed(http) == {"garden": None}


async def test_a_first_visit_still_counts_what_changed_after_it(world, step, http):
    world.card_as("needs_me", "merge", step)
    world.was(a_page(), first=True)
    assert (await listed(http))["garden"]["count"] == 1


async def test_a_project_never_looked_at_counts_nothing(world, step, http):
    world.card_as("needs_me", "merge", step)
    assert await listed(http) == {"garden": None}


@pytest.mark.parametrize(
    ("then", "ago", "count"),
    [("stalled", HOUR, 1), ("in_flight", QUIET, 0)],
    ids=["heard_again", "gone_quiet"],
)
async def test_the_list_and_a_stalled_card(world, step, http, then, ago, count):
    card = world.card_as("in_flight", "built", step)
    world.moves[uid("built")] = world.now - ago
    world.was(a_page(cards={card: then}))
    found = (await listed(http))["garden"]
    assert (found["count"] if found else 0) == count


async def test_the_list_counts_each_projects_own_cards_in_one_query(world, http):
    garden, orchard = world.project("garden"), world.project("orchard")
    shed = world.project("shed")
    for key, step in (("one", garden), ("two", orchard), ("three", orchard), ("four", shed)):
        world.card_as("needs_me", key, step)
    world.was(a_page(), "garden")
    world.was(a_page(), "orchard")
    found = await listed(http)
    assert {slug: m and m["count"] for slug, m in found.items()} == {
        "garden": 1,
        "orchard": 2,
        "shed": None,
    }
    assert len(world.looks_said()) == 1


@pytest.mark.parametrize("with_lines", [True, False], ids=["with_lines", "without_lines"])
async def test_list_projects_neither_reads_looks_nor_carries_moved(world, step, with_lines):
    world.card_as("needs_me", "merge", step)
    world.was(a_page())
    [found] = await projects.list_projects(with_lines=with_lines)
    assert "moved" not in found
    assert world.looks_said() == []


@pytest.mark.parametrize(
    "read",
    [projects.board, live.summary, lambda: tools.handle("board_projects", {"detail": "full"})],
    ids=["board", "live", "tool"],
)
async def test_only_the_projects_route_reads_looks(world, step, http, read):
    world.card_as("needs_me", "merge", step)
    world.was(a_page())
    found = await read()
    assert "garden" in str(found)
    assert world.looks_said() == []
    await listed(http)
    assert world.looks_said()


LOOK = "/board/projects/trail-map/look"
MOVED = {
    "since": "2026-12-28T09:30:00+00:00",
    "cards": [f"item:{uuid.UUID(int=1)}"],
    "steps": [],
    "parts": ["gate"],
    "opened": ["loose"],
}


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


@pytest.mark.parametrize("value", [None, MOVED], ids=["first_visit", "moved"])
async def test_a_look_answers_200_with_what_moved(api, look, value):
    look.return_value = value
    res = await api.post(LOOK, json={})
    assert (res.status_code, res.json()) == (200, {"moved": value})
    assert sent(look) == ("trail-map", None)


@pytest.mark.parametrize(
    "ref",
    ["loose", "earlier", "a", "part:place", f"card:item:{uuid.UUID(int=1)}", "a" * 120],
    ids=["loose", "earlier", "one_character", "part", "card", "120_characters"],
)
async def test_a_look_takes_any_ref_up_to_120_characters(api, look, ref):
    res = await api.post(LOOK, json={"opened": ref})
    assert res.status_code == 200
    assert sent(look) == ("trail-map", ref)


@pytest.mark.parametrize(
    "ref",
    ["", "a" * 121, "part:\x00", 5, ["loose"]],
    ids=["empty", "121_characters", "nul", "number", "list"],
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
