"""The lines on both project routes, read from real rows; runs where TEST_DATABASE_URL is set."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI

from app import db as app_db
from app.backlog import store as backlog_store
from app.board import plans, projects, service
from app.routers import board as board_router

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


def ago(**delta) -> datetime:
    return datetime.now(UTC) - timedelta(**delta)


def day(moment: datetime) -> str:
    return moment.astimezone(ZoneInfo("America/New_York")).date().isoformat()


@pytest.fixture
async def db(pool):
    for statement in _CLEAR:
        await pool.execute(statement)
    return pool


@pytest.fixture
async def http():
    app = FastAPI()
    app.include_router(board_router.router, prefix="/board")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


async def project(slug: str, **fields) -> uuid.UUID:
    """A project with one workstream; the workstream's id."""
    await projects.create_project(slug=slug, title=slug.title(), **fields)
    step = await projects.create_workstream(slug, title="A first walk")
    return uuid.UUID(step["id"])


async def card(db, ws: uuid.UUID, title: str, **cols) -> str:
    base = {
        "type": "planned",
        "status": "new",
        "title": title,
        "fingerprint": f"{ws} {title}".lower(),
        "source": "console",
        "workstream_id": ws,
    } | cols
    marks = ", ".join(f"${i}" for i in range(1, len(base) + 1))
    found = await db.fetchval(
        f"INSERT INTO backlog_items ({', '.join(base)}) VALUES ({marks}) RETURNING id",
        *base.values(),
    )
    return f"item:{found}"


async def lines(http, slug: str) -> dict:
    """The lines of one project, the same on both routes."""
    listed = (await http.get("/board/projects")).json()["projects"]
    one = await http.get(f"/board/projects/{slug}")
    assert one.status_code == 200
    [found] = [p["lines"] for p in listed if p["slug"] == slug]
    assert one.json()["lines"] == found
    return found


async def test_both_routes_carry_the_three_lines(db, http):
    ws = await project("garden")
    finished, stopped, waiting = ago(days=3), ago(days=5), ago(days=4)
    done = await card(db, ws, "Dig the bed", status="done", decided_at=finished)
    begun = await card(db, ws, "Hang the gate", session_label="work", updated_at=stopped, rank=2)
    ready = await card(
        db,
        ws,
        "Slice 2: Fill the pond",
        pr_repo="someone/garden",
        pr_number=7,
        updated_at=waiting,
        rank=1,
    )
    await db.execute(
        "INSERT INTO pr_snapshots (repo, number, state, checks, fetched_at)"
        " VALUES ('someone/garden', 7, 'open', $1, NOW())",
        json.dumps({"state": "passing"}),
    )
    assert await lines(http, "garden") == {
        "group": "you",
        "landed": {
            "text": "Dig the bed",
            "card_id": done,
            "count": 1,
            "from": day(finished),
            "to": day(finished),
        },
        "half": {
            "text": "Hang the gate",
            "card_id": begun,
            "count": 1,
            "moving": 0,
            "state": "stopped",
            "since": day(stopped),
        },
        "next": {
            "text": "Fill the pond",
            "act": "merge",
            "card_id": ready,
            "workstream_id": None,
            "since": day(waiting),
        },
    }


async def test_of_two_equal_cards_the_one_filed_first_is_next(db, http):
    ws = await project("garden")
    await card(db, ws, "Newer", created_at=ago(days=2))
    older = await card(db, ws, "Older", created_at=ago(days=20))
    await card(db, ws, "Newest", created_at=ago(days=1))
    assert (await lines(http, "garden"))["next"]["card_id"] == older


async def walks(slug: str, *links: str) -> None:
    """A plan whose map has one stop, on `links`; its body has a section `gate`."""
    await plans.create(
        slug=slug,
        title="The next walks",
        body="# The next walks\n\nWhat gets built next.\n\n## The gate {#gate}\n\nHang it.\n",
        author="pryce",
        reason="first draft",
    )
    stop = {"id": "gate", "lane": "main", "title": "Open the gate", "links": list(links)}
    drawn = {"lanes": [{"id": "main", "name": "Main"}], "stops": [stop], "edges": []}
    await plans.patch_map(
        slug, ops=[{"op": "put_map", "map": drawn}], author="pryce", reason="draw the road"
    )


async def draw(slug: str, road: str) -> None:
    """Give the project a map of its own whose road is the plan `road`."""
    part = {"id": "place", "name": "Places", "what": "Where things are"}
    await projects.save_map(slug, {"parts": [part], "links": [], "road": road}, 0)


async def mapped(db, slug: str, *, own_map: bool) -> tuple[str, str]:
    """A project with a best-ranked card and a card on a road; both ids."""
    ws = await project(slug)
    ranked = await card(db, ws, "Ranked first", rank=1)
    road = await card(db, ws, "On the road")
    await walks(f"{slug}-walks", road)
    if own_map:
        await draw(slug, f"{slug}-walks")
    return ranked, road


async def test_a_project_with_a_map_takes_its_next_from_the_road(db, http):
    _, road = await mapped(db, "garden", own_map=True)
    assert (await lines(http, "garden"))["next"]["card_id"] == road


async def test_a_project_without_a_map_takes_its_best_ranked_card(db, http):
    ranked, _ = await mapped(db, "orchard", own_map=False)
    assert (await lines(http, "orchard"))["next"]["card_id"] == ranked


async def test_empty_and_paused_projects_get_lines_too(db, http):
    await projects.create_project(slug="bare", title="Bare")
    await project("shelved", state="paused")
    bare = await lines(http, "bare")
    assert (bare["group"], bare["landed"], bare["half"]) == ("open", None, None)
    assert bare["next"] == {
        "text": "No steps yet",
        "act": "split",
        "card_id": None,
        "workstream_id": None,
        "since": None,
    }
    shelved = await lines(http, "shelved")
    assert (shelved["group"], shelved["next"]["act"]) == ("rest", "split")


def key(card_id: str) -> uuid.UUID:
    return uuid.UUID(card_id.removeprefix("item:"))


async def test_closing_the_top_ranked_card_moves_no_other_projects_card(db, http):
    ws = await project("garden")
    other = await project("orchard")
    stopped = ago(days=9)
    top = await card(db, other, "Prune the trees", rank=1)
    begun = await card(db, ws, "Hang the gate", session_label="work", rank=2, updated_at=stopped)
    await db.execute(
        "INSERT INTO card_events (item_id, at, kind, actor) VALUES ($1, $2, 'started', 'pryce')",
        key(begun),
        stopped,
    )
    before = await lines(http, "garden")
    assert before["group"] == "stopped"
    assert (before["next"]["act"], before["next"]["card_id"]) == ("resume", begun)
    assert before["next"]["since"] == day(stopped)
    await db.execute(
        "UPDATE backlog_items SET status = 'done', decided_at = NOW() WHERE id = $1", key(top)
    )
    await backlog_store.normalize_ranks()
    shifted = await db.fetchrow(
        "SELECT rank, updated_at FROM backlog_items WHERE id = $1", key(begun)
    )
    assert shifted["rank"] == 1 and shifted["updated_at"] == stopped
    assert await lines(http, "garden") == before


async def test_parked_cards_are_offered_when_nothing_else_is_left(db, http):
    ws = await project("garden")
    await card(db, ws, "Dig the bed", status="done", decided_at=ago(days=1))
    await card(db, ws, "Build the shed", status="parked")
    await card(db, await project("orchard"), "Plant a pear", status="parked")
    assert (await lines(http, "garden"))["next"] == {
        "text": "1 parked card",
        "act": "unpark",
        "card_id": None,
        "workstream_id": str(ws),
        "since": None,
    }
    later = await projects.create_workstream("garden", title="A second walk")
    for title in ("Paint the fence", "Lay the path"):
        await card(db, uuid.UUID(later["id"]), title, status="parked")
    found = (await lines(http, "garden"))["next"]
    assert (found["act"], found["text"]) == ("unpark", "3 parked cards")
    assert found["workstream_id"] is None
    shown = (await http.get("/board/projects/garden")).json()
    assert [c["title"] for w in shown["workstreams"] for c in w["cards"]] == ["Dig the bed"]


async def test_a_road_passes_over_another_projects_card(db, http):
    theirs = await card(db, await project("orchard"), "Prune the trees")
    garden, meadow = await project("garden"), await project("meadow")
    await card(db, garden, "Ranked in the garden", rank=1)
    own = await card(db, garden, "On the road")
    ranked = await card(db, meadow, "Ranked in the meadow", rank=2)
    await card(db, meadow, "Unranked")
    await walks("garden-walks", theirs, own)
    await walks("meadow-walks", theirs)
    await draw("garden", "garden-walks")
    await draw("meadow", "meadow-walks")
    assert (await lines(http, "garden"))["next"]["card_id"] == own
    assert (await lines(http, "meadow"))["next"]["card_id"] == ranked


async def test_a_deleted_road_plan_leaves_the_best_ranked_card(db, http):
    ranked, _ = await mapped(db, "garden", own_map=True)
    await db.execute("DELETE FROM plans WHERE slug = 'garden-walks'")
    assert (await lines(http, "garden"))["next"]["card_id"] == ranked


async def test_two_plans_sharing_a_section_id_keep_their_own_cards(db, http):
    own, open_cards = {}, {}
    for slug in ("garden", "orchard"):
        ws = await project(slug)
        await card(db, ws, f"Ranked in the {slug}", rank=1 if slug == "garden" else 2)
        await walks(f"{slug}-walks", "section:gate")
        await draw(slug, f"{slug}-walks")
        plan_id = await db.fetchval("SELECT id FROM plans WHERE slug = $1", f"{slug}-walks")
        bound = {"plan_id": plan_id, "plan_section": "gate", "plan_version": 1}
        open_cards[slug] = await card(db, ws, f"Gate of the {slug}", **bound)
        parked = await card(db, ws, f"Latch of the {slug}", status="parked", **bound)
        own[f"{slug}-walks"] = {open_cards[slug], parked}
    maps = await plans.current_maps(list(own), await service.cards(all_done=True))
    for slug, cards in own.items():
        [stop] = maps[slug]["stops"]
        assert {c["id"] for c in stop["resolved"]["cards"]} == cards
    for slug, card_id in open_cards.items():
        assert (await lines(http, slug))["next"]["card_id"] == card_id


class Counted:
    """The pool, counting each query asked of it and each connection it lends."""

    _QUERIES = ("fetch", "fetchrow", "fetchval", "execute", "acquire")

    def __init__(self, inner) -> None:
        self.inner = inner
        self.asked = 0

    def __getattr__(self, name):
        found = getattr(self.inner, name)
        if name not in self._QUERIES:
            return found

        def counted(*args, **kwargs):
            self.asked += 1
            return found(*args, **kwargs)

        return counted


async def test_reading_more_mapped_projects_asks_no_more_queries(db, monkeypatch):
    counted = Counted(db)
    asked = []
    for start, end in ((0, 2), (2, 12)):
        for i in range(start, end):
            await mapped(db, f"plot{i}", own_map=True)
        monkeypatch.setattr(app_db, "_pool", counted)
        counted.asked = 0
        listed = await projects.list_projects()
        asked.append(counted.asked)
        monkeypatch.setattr(app_db, "_pool", db)
        assert len(listed) == end and all(p["lines"] for p in listed)
    assert asked[1] == asked[0]
