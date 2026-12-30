"""Looks on Postgres: migration 066, when a visit begins, and `moved` over real rows."""

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.encoders import jsonable_encoder

from app.board import projects
from app.config import settings
from app.main import app
from tests.test_project_looks import page_of

MIGRATION = Path(__file__).parents[2] / "app" / "migrations" / "066_project_looks.sql"
SLUG = "trail-map"
LOOK = f"/board/projects/{SLUG}/look"
MINUTE = timedelta(minutes=1)

_CLEAR = (
    "DELETE FROM project_looks",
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
async def base(pool):
    for statement in _CLEAR:
        await pool.execute(statement)
    return pool


@pytest.fixture
async def http(monkeypatch):
    monkeypatch.setattr(settings, "api_key", "")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


def now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def drawn(*ids: str) -> dict:
    parts = [{"id": p, "name": p.title(), "what": "Somewhere"} for p in ids]
    return {"parts": parts, "links": []}


async def project(pool, slug: str = SLUG) -> uuid.UUID:
    await projects.create_project(slug=slug, title=slug.replace("-", " ").title())
    await projects.save_map(slug, drawn("place"), 0)
    return await pool.fetchval("SELECT id FROM projects WHERE slug = $1", slug)


async def look(opened: str | None = None, slug: str = SLUG) -> dict | None:
    from app.board import looks

    return jsonable_encoder(await looks.look(slug, opened))


def _sorted(page: dict | None) -> dict | None:
    return page and page | {"past": sorted(page["past"]), "parts": sorted(page["parts"])}


async def row(pool, pid: uuid.UUID) -> dict:
    found = dict(await pool.fetchrow("SELECT * FROM project_looks WHERE project_id = $1", pid))
    for name in ("opened", "before", "seen"):
        found[name] = json.loads(found[name]) if found[name] else None
    return found | {"before": _sorted(found["before"]), "seen": _sorted(found["seen"])}


async def body() -> dict:
    return jsonable_encoder(await projects.get_map(SLUG))


async def age(pool, pid: uuid.UUID, ago: timedelta) -> datetime:
    """Move the last look into the past; the time it now says."""
    when = now() - ago
    await pool.execute("UPDATE project_looks SET looked_at = $2 WHERE project_id = $1", pid, when)
    return when


async def next_visit(pool, pid: uuid.UUID, opened: str | None = None) -> datetime:
    aged = await age(pool, pid, 11 * MINUTE)
    await look(opened)
    return aged


async def _step(title: str) -> uuid.UUID:
    return uuid.UUID((await projects.create_workstream(SLUG, title=title))["id"])


async def _card(pool, step: uuid.UUID, title: str, **cols) -> uuid.UUID:
    values = {
        "type": "planned",
        "status": "shortlisted",
        "title": title,
        "fingerprint": title.lower(),
        "source": "console",
        "workstream_id": step,
    } | cols
    marks = ", ".join(f"${i}" for i in range(1, len(values) + 1))
    return await pool.fetchval(
        f"INSERT INTO backlog_items ({', '.join(values)}) VALUES ({marks}) RETURNING id",
        *values.values(),
    )


async def _finish(pool, card: uuid.UUID) -> None:
    await pool.execute(
        "UPDATE backlog_items SET status = 'done', decided_at = NOW(), session_label = NULL "
        "WHERE id = $1",
        card,
    )


async def _start(pool, card: uuid.UUID) -> None:
    await pool.execute(
        "UPDATE backlog_items SET status = 'shortlisted', decided_at = NULL, "
        "session_label = 'work' WHERE id = $1",
        card,
    )


async def test_migration_066_has_its_columns_and_runs_twice(base):
    await base.execute(MIGRATION.read_text(encoding="utf-8"))
    rows = await base.fetch(
        "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
        "WHERE table_name = 'project_looks'"
    )
    found = {r["column_name"]: (r["data_type"], r["is_nullable"]) for r in rows}
    assert set(found) == {"project_id", "since", "looked_at", "opened", "before", "seen"}
    assert found["project_id"] == ("uuid", "NO")
    assert found["since"] == ("timestamp with time zone", "YES")
    assert found["looked_at"] == ("timestamp with time zone", "NO")
    assert found["opened"][0] == "jsonb"
    assert found["before"] == ("jsonb", "YES")
    assert found["seen"] == ("jsonb", "NO")


async def test_the_very_first_look_stores_the_page_and_nothing_before_it(base):
    pid = await project(base)
    await _card(base, await _step("A walk"), "Lay the path", session_label="work")
    earliest = datetime.now(UTC) - MINUTE
    assert await look() is None
    found = await row(base, pid)
    assert (found["since"], found["before"], found["opened"]) == (None, None, [])
    assert found["seen"] == page_of(await body())
    assert earliest < found["looked_at"] < datetime.now(UTC) + MINUTE
    assert (await body())["moved"] is None


async def test_each_ref_is_kept_once(base):
    pid = await project(base)
    for ref in ("loose", "earlier", "part:place", "loose"):
        await look(ref)
    assert (await row(base, pid))["opened"] == ["loose", "earlier", "part:place"]


async def test_opened_holds_at_most_200(base):
    pid = await project(base)
    for n in range(201):
        await look(f"part:p{n}")
    assert len((await row(base, pid))["opened"]) == 200


async def test_a_look_within_ten_minutes_is_the_same_visit(base):
    pid = await project(base)
    await look()
    await next_visit(base, pid, "loose")
    first = await row(base, pid)
    await projects.save_map(SLUG, drawn("place", "shop"), 1)
    aged = await age(base, pid, 9 * MINUTE)
    answered = await look("earlier")
    found = await row(base, pid)
    assert (found["since"], found["before"]) == (first["since"], first["before"])
    assert found["opened"] == ["loose", "earlier"]
    assert found["seen"] == page_of(await body())
    assert found["seen"]["parts"] == ["place", "shop"]
    assert found["looked_at"] > aged + 8 * MINUTE
    assert answered == (await body())["moved"]
    assert answered["parts"] == ["shop"]


@pytest.mark.parametrize(("ref", "kept"), [("earlier", ["earlier"]), (None, [])])
async def test_a_look_after_ten_minutes_begins_a_new_visit(base, ref, kept):
    pid = await project(base)
    await look("loose")
    old = await row(base, pid)
    await projects.save_map(SLUG, drawn("place", "shop"), 1)
    aged = await next_visit(base, pid, ref)
    found = await row(base, pid)
    assert (found["since"], found["before"], found["opened"]) == (aged, old["seen"], kept)
    assert found["seen"] == page_of(await body())
    assert found["looked_at"] > aged + 10 * MINUTE


async def test_a_second_visit_where_nothing_changed_says_so(base):
    pid = await project(base)
    await _card(base, await _step("A walk"), "Lay the path", session_label="work")
    await look()
    aged = await age(base, pid, 11 * MINUTE)
    moved = await look()
    assert datetime.fromisoformat(moved["since"]) == aged
    assert (moved["cards"], moved["steps"], moved["parts"], moved["opened"]) == ([], [], [], [])
    assert moved == (await body())["moved"]


async def test_the_looks_answer_compares_with_the_visit_just_before(base, http):
    pid = await project(base)
    walk = await _step("A walk")
    path = await _card(base, walk, "Lay the path", session_label="work")
    gate = await _card(base, walk, "Mend the gate")
    await look()
    await _finish(base, path)
    await next_visit(base, pid)
    await _start(base, gate)
    stale = (await body())["moved"]
    assert set(stale["cards"]) == {f"item:{path}", f"item:{gate}"}
    await age(base, pid, 11 * MINUTE)
    res = await http.post(LOOK, json={})
    assert res.status_code == 200
    assert res.json()["moved"]["cards"] == [f"item:{gate}"]
    assert res.json() == {"moved": (await body())["moved"]}


async def test_a_new_part_stays_new_until_the_next_visit(base):
    pid = await project(base)
    await look()
    await projects.save_map(SLUG, drawn("place", "gate"), 1)
    await next_visit(base, pid)
    assert (await body())["moved"]["parts"] == ["gate"]
    await look("part:gate")
    moved = (await body())["moved"]
    assert (moved["parts"], moved["opened"]) == (["gate"], ["part:gate"])
    await next_visit(base, pid)
    assert (await body())["moved"]["parts"] == []


async def test_looks_at_once_after_a_gap_start_one_visit(base):
    pid = await project(base)
    await look("loose")
    old = await row(base, pid)
    aged = await age(base, pid, 11 * MINUTE)
    refs = [f"part:p{n}" for n in range(8)]
    await asyncio.gather(*(look(ref) for ref in refs))
    found = await row(base, pid)
    assert (found["since"], found["before"]) == (aged, old["seen"])
    assert sorted(found["opened"]) == refs


async def test_first_looks_at_once_are_one_first_look(base):
    pid = await project(base)
    refs = [f"part:p{n}" for n in range(8)]
    await asyncio.gather(*(look(ref) for ref in refs))
    found = await row(base, pid)
    assert (found["since"], found["before"]) == (None, None)
    assert sorted(found["opened"]) == refs


async def test_looking_at_an_unknown_project_writes_nothing(base):
    with pytest.raises(projects.ProjectError, match="ghost"):
        await look(slug="ghost")
    assert await base.fetchval("SELECT count(*) FROM project_looks") == 0


async def test_reading_the_map_or_the_list_is_not_a_look(base, http):
    pid = await project(base)
    await body()
    await http.get("/board/projects")
    assert await base.fetchval("SELECT count(*) FROM project_looks") == 0
    await look()
    aged = await age(base, pid, 30 * MINUTE)
    await body()
    await http.get("/board/projects")
    assert (await row(base, pid))["looked_at"] == aged


async def test_the_route_records_a_look(base, http):
    pid = await project(base)
    res = await http.post(LOOK, json={"opened": "loose"})
    assert (res.status_code, res.json()) == (200, {"moved": None})
    assert (await row(base, pid))["opened"] == ["loose"]


async def _listed(http) -> dict | None:
    res = await http.get("/board/projects")
    [found] = [p for p in res.json()["projects"] if p["slug"] == SLUG]
    return found["moved"]


async def test_the_map_and_the_list_say_what_changed(base, http):
    pid = await project(base)
    walk = await _step("A walk")
    path = await _card(base, walk, "Lay the path", session_label="work")
    gate = await _card(base, walk, "Mend the gate")
    pond = await _card(base, walk, "Dig the pond", status="done", decided_at=now() - 60 * MINUTE)
    await _card(base, walk, "Paint the shed", status="done", decided_at=now() - 60 * MINUTE)
    await look()
    await next_visit(base, pid)
    assert await _listed(http) is None

    await _finish(base, path)
    await _start(base, gate)
    await _start(base, pond)

    moved = (await body())["moved"]
    assert set(moved["cards"]) == {f"item:{path}", f"item:{gate}", f"item:{pond}"}
    assert moved["steps"] == []
    listed = await _listed(http)
    assert listed["count"] == 3
    assert datetime.fromisoformat(listed["since"]) == (await row(base, pid))["looked_at"]
    await look()
    assert await _listed(http) is None
