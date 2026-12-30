"""The lines on both project routes, read from real rows; runs where TEST_DATABASE_URL is set."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI

from app import db as app_db
from app.board import plans, projects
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


async def walks(slug: str, linked: str) -> None:
    """A plan whose map has one stop, on the card `linked`."""
    await plans.create(
        slug=slug,
        title="The next walks",
        body="# The next walks\n\nWhat gets built next.\n",
        author="pryce",
        reason="first draft",
    )
    stop = {"id": "gate", "lane": "main", "title": "Open the gate", "links": [linked]}
    drawn = {"lanes": [{"id": "main", "name": "Main"}], "stops": [stop], "edges": []}
    await plans.patch_map(
        slug, ops=[{"op": "put_map", "map": drawn}], author="pryce", reason="draw the road"
    )


async def mapped(db, slug: str, *, own_map: bool) -> tuple[str, str]:
    """A project with a best-ranked card and a card on a road; both ids."""
    ws = await project(slug)
    ranked = await card(db, ws, "Ranked first", rank=1)
    road = await card(db, ws, "On the road")
    await walks(f"{slug}-walks", road)
    if own_map:
        part = {"id": "place", "name": "Places", "what": "Where things are"}
        await projects.save_map(slug, {"parts": [part], "links": [], "road": f"{slug}-walks"}, 0)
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
    assert bare["next"]["act"] == "finish"
    shelved = await lines(http, "shelved")
    assert (shelved["group"], shelved["next"]["act"]) == ("rest", "split")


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
