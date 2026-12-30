"""Looks on Postgres: migration 066, when a visit begins, and `moved` over real rows."""

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from app.board import projects
from app.config import settings
from app.main import app

MIGRATION = Path(__file__).parents[2] / "app" / "migrations" / "066_project_looks.sql"
SLUG = "trail-map"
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


def now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def drawn(*ids: str) -> dict:
    parts = [{"id": p, "name": p.title(), "what": "Somewhere"} for p in ids]
    return {"parts": parts, "links": []}


async def project(pool, slug: str = SLUG, parts=("place",)) -> uuid.UUID:
    await projects.create_project(slug=slug, title=slug.replace("-", " ").title())
    if parts:
        await projects.save_map(slug, drawn(*parts), 0)
    return await pool.fetchval("SELECT id FROM projects WHERE slug = $1", slug)


async def look(opened: str | None = None, slug: str = SLUG) -> None:
    from app.board import looks

    await looks.look(slug, opened)


async def read(pid: uuid.UUID) -> dict:
    from app.board import looks

    return (await looks.read([pid]))[pid]


async def age(pool, pid: uuid.UUID, ago: timedelta) -> datetime:
    """Move the last look into the past; the time it now says."""
    when = now() - ago
    await pool.execute("UPDATE project_looks SET looked_at = $2 WHERE project_id = $1", pid, when)
    return when


async def test_migration_066_has_its_columns_and_runs_twice(base):
    await base.execute(MIGRATION.read_text(encoding="utf-8"))
    rows = await base.fetch(
        "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
        "WHERE table_name = 'project_looks'"
    )
    found = {r["column_name"]: (r["data_type"], r["is_nullable"]) for r in rows}
    assert found["project_id"] == ("uuid", "NO")
    assert found["since"] == ("timestamp with time zone", "YES")
    assert found["looked_at"] == ("timestamp with time zone", "NO")
    assert found["opened"][0] == found["parts"][0] == "jsonb"


async def test_the_very_first_look_sets_no_since(base):
    pid = await project(base)
    before = datetime.now(UTC) - MINUTE
    await look()
    row = await read(pid)
    assert row["since"] is None
    assert before < row["looked_at"] < datetime.now(UTC) + MINUTE
    assert row["opened"] == []


async def test_a_first_look_keeps_what_was_opened(base):
    pid = await project(base)
    await look("part:place")
    assert (await read(pid))["opened"] == ["part:place"]


async def test_a_project_never_looked_at_is_not_read(base):
    from app.board import looks

    seen, unseen = await project(base), await project(base, "river-map")
    await look("part:place")
    found = await looks.read([seen, unseen])
    assert set(found) == {seen}
    assert set(found[seen]) >= {"since", "looked_at", "opened", "parts"}


async def test_each_project_has_its_own_look(base):
    from app.board import looks

    first, second = await project(base), await project(base, "river-map")
    await look("part:place")
    await look("part:shop", slug="river-map")
    found = await looks.read([first, second])
    assert (found[first]["opened"], found[second]["opened"]) == (["part:place"], ["part:shop"])


async def test_a_look_within_ten_minutes_is_the_same_visit(base):
    pid = await project(base)
    await look("part:place")
    since = now() - timedelta(days=3)
    await base.execute("UPDATE project_looks SET since = $2 WHERE project_id = $1", pid, since)
    aged = await age(base, pid, 9 * MINUTE)
    await look("part:shop")
    row = await read(pid)
    assert row["since"] == since
    assert row["opened"] == ["part:place", "part:shop"]
    assert row["looked_at"] > aged + 8 * MINUTE


async def test_a_look_after_ten_minutes_begins_a_new_visit(base):
    pid = await project(base, parts=("place", "shop"))
    await look("part:place")
    aged = await age(base, pid, 11 * MINUTE)
    await look("part:shop")
    row = await read(pid)
    assert row["since"] == aged
    assert row["opened"] == ["part:shop"]
    assert sorted(row["parts"]) == ["place", "shop"]
    assert row["looked_at"] > aged + 10 * MINUTE


async def test_a_new_visit_with_nothing_opened_starts_empty(base):
    pid = await project(base)
    await look("part:place")
    await age(base, pid, 11 * MINUTE)
    await look()
    assert (await read(pid))["opened"] == []


async def test_a_part_added_during_a_visit_is_new_until_the_next_one(base):
    pid = await project(base)
    await look()
    await age(base, pid, 11 * MINUTE)
    await look()
    assert (await projects.get_map(SLUG))["moved"] is None
    await projects.save_map(SLUG, drawn("place", "gate"), 1)
    await look("part:gate")
    moved = (await projects.get_map(SLUG))["moved"]
    assert (moved["parts"], moved["opened"]) == (["gate"], ["part:gate"])
    await age(base, pid, 11 * MINUTE)
    await look()
    assert (await projects.get_map(SLUG))["moved"] is None


async def test_a_part_added_between_visits_is_new_in_the_next_one(base):
    pid = await project(base)
    await look()
    await age(base, pid, 11 * MINUTE)
    await projects.save_map(SLUG, drawn("place", "gate"), 1)
    await look()
    assert (await projects.get_map(SLUG))["moved"]["parts"] == ["gate"]


async def test_opened_holds_at_most_200(base):
    pid = await project(base)
    for n in range(201):
        await look(f"part:p{n}")
    assert len((await read(pid))["opened"]) == 200


async def test_looks_at_once_after_a_gap_start_one_visit(base):
    pid = await project(base)
    await look("part:old")
    aged = await age(base, pid, 11 * MINUTE)
    refs = [f"part:p{n}" for n in range(8)]
    await asyncio.gather(*(look(ref) for ref in refs))
    row = await read(pid)
    assert row["since"] == aged
    assert sorted(row["opened"]) == refs


async def test_first_looks_at_once_are_one_first_look(base):
    pid = await project(base)
    refs = [f"part:p{n}" for n in range(8)]
    await asyncio.gather(*(look(ref) for ref in refs))
    row = await read(pid)
    assert row["since"] is None
    assert sorted(row["opened"]) == refs


async def test_looking_at_an_unknown_project_writes_nothing(base):
    with pytest.raises(projects.ProjectError, match="ghost"):
        await look(slug="ghost")
    assert await base.fetchval("SELECT count(*) FROM project_looks") == 0


async def test_reading_the_map_is_not_a_look(base):
    pid = await project(base)
    await projects.get_map(SLUG)
    await projects.list_projects()
    assert await base.fetchval("SELECT count(*) FROM project_looks") == 0
    await look()
    aged = await age(base, pid, 30 * MINUTE)
    await projects.get_map(SLUG)
    await projects.list_projects()
    assert (await read(pid))["looked_at"] == aged


async def test_the_route_records_a_look(base, monkeypatch):
    monkeypatch.setattr(settings, "api_key", "")
    pid = await project(base)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.post(f"/board/projects/{SLUG}/look", json={"opened": "part:place"})
    assert res.status_code == 204
    assert (await read(pid))["opened"] == ["part:place"]


async def _step(title: str) -> uuid.UUID:
    return uuid.UUID((await projects.create_workstream(SLUG, title=title))["id"])


async def _card(pool, step: uuid.UUID, title: str, **cols) -> uuid.UUID:
    row = {
        "type": "planned",
        "status": "shortlisted",
        "title": title,
        "fingerprint": title.lower(),
        "source": "console",
        "workstream_id": step,
        "updated_at": now() - timedelta(days=9),
    } | cols
    marks = ", ".join(f"${i}" for i in range(1, len(row) + 1))
    return await pool.fetchval(
        f"INSERT INTO backlog_items ({', '.join(row)}) VALUES ({marks}) RETURNING id",
        *row.values(),
    )


async def _event(pool, card: uuid.UUID, when: datetime) -> None:
    await pool.execute(
        "INSERT INTO card_events (item_id, at, kind, actor) VALUES ($1, $2, 'started', 'pryce')",
        card,
        when,
    )


async def _heartbeat(pool, card: uuid.UUID) -> None:
    await pool.execute(
        """
        INSERT INTO agent_sessions (session_id, card_id, started_at, last_heard_at,
                                    meta_ts, meta_seq, state, state_ts, state_seq)
        VALUES ($1, $2, NOW(), NOW(), 0, 0, 'running', 0, 0)
        """,
        uuid.uuid4().hex,
        card,
    )


async def _listed() -> dict | None:
    [found] = [p for p in await projects.list_projects() if p["slug"] == SLUG]
    return found["moved"]


def _at(value) -> datetime:
    return datetime.fromisoformat(value) if isinstance(value, str) else value


async def test_the_map_and_the_list_count_real_moves(base):
    pid = await project(base)
    fresh, quiet = await _step("A walk"), await _step("A rest")
    finished = await _card(
        base, fresh, "Dig the pond", status="done", decided_at=now() - 30 * MINUTE
    )
    worked = await _card(base, fresh, "Lay the path", session_label="work")
    old = await _card(
        base, quiet, "Mend the gate", status="done", decided_at=now() - timedelta(days=4)
    )
    heard = await _card(base, quiet, "Paint the shed", session_label="work")
    await _event(base, heard, now() - timedelta(days=2))
    await _heartbeat(base, heard)

    await look()
    await age(base, pid, 60 * MINUTE)
    await look("part:place")
    since = (await read(pid))["since"]
    await _event(base, worked, now() - 30 * MINUTE)

    moved = (await projects.get_map(SLUG))["moved"]
    assert _at(moved["since"]) == since
    assert set(moved["cards"]) == {f"item:{finished}", f"item:{worked}"}
    assert f"item:{old}" not in moved["cards"]
    assert moved["steps"] == [str(fresh)]
    assert (moved["parts"], moved["opened"]) == ([], ["part:place"])

    assert await _listed() is None
    looked_at = await age(base, pid, 45 * MINUTE)
    listed = await _listed()
    assert listed["count"] == 2
    assert _at(listed["since"]) == looked_at


async def test_opened_is_stored_as_a_list_of_refs(base):
    pid = await project(base)
    await look("part:place")
    stored = await base.fetchval("SELECT opened FROM project_looks WHERE project_id = $1", pid)
    assert json.loads(stored) == ["part:place"]
