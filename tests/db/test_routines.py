"""Routines on Postgres: a full round trip, two taps at once and migration 059."""

import asyncio
import uuid

import asyncpg
import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from app.migrations import run_migrations
from app.routers import routines as routines_router

DAY = "2026-12-29"
ONE = str(uuid.UUID(int=1))
TWO = str(uuid.UUID(int=2))
SHEETS = {
    "day": DAY,
    "title": "Change the bed sheets",
    "rhythm": {"from": "done", "every": 2, "unit": "weeks"},
    "last_done": "2026-12-14",
}


@pytest.fixture
async def db(pool):
    await pool.execute("DELETE FROM routines")
    return pool


@pytest_asyncio.fixture
async def api(db):
    app = FastAPI()
    app.include_router(routines_router.router, prefix="/routines")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def _tap(api, verb: str, next_day: str, key: str = ONE) -> httpx.Response:
    return await api.post(f"/routines/{key}/{verb}", json={"day": DAY, "next": next_day})


async def test_every_field_comes_back_from_the_table(api):
    saved = (await api.put(f"/routines/{ONE}", json=SHEETS)).json()["routines"]
    assert saved == [
        {
            "id": ONE,
            "title": SHEETS["title"],
            "rhythm": SHEETS["rhythm"],
            "last_done": "2026-12-14",
            "next": "2026-12-28",
            "gaps": [],
            "ticked_today": False,
        }
    ]
    ticked = (await _tap(api, "done", "2026-12-28")).json()["routines"][0]
    assert (ticked["next"], ticked["gaps"], ticked["ticked_today"]) == ("2027-01-12", [15], True)
    undone = await api.post(f"/routines/{ONE}/undo", json={"day": DAY})
    assert undone.json()["routines"] == saved


async def test_two_taps_at_once_count_once(api, db):
    await api.put(f"/routines/{ONE}", json=SHEETS)
    answers = await asyncio.gather(*(_tap(api, "done", "2026-12-28") for _ in range(4)))
    assert sorted(a.status_code for a in answers) == [200, 409, 409, 409]
    assert await db.fetchval("SELECT gaps FROM routines") == [15]


async def test_the_same_new_routine_saved_twice_at_once_is_one_row(api, db):
    await asyncio.gather(*(api.put(f"/routines/{ONE}", json=SHEETS) for _ in range(4)))
    assert await db.fetchval("SELECT count(*) FROM routines") == 1


async def test_a_stopped_routine_keeps_its_row_and_returns_to_its_place(api, db):
    for key in (ONE, TWO):
        await api.put(f"/routines/{key}", json=SHEETS)
    left = (await _tap(api, "stop", "2026-12-28")).json()["routines"]
    assert [r["id"] for r in left] == [TWO]
    assert await db.fetchval("SELECT count(*) FROM routines") == 2
    back = (await api.post(f"/routines/{ONE}/undo", json={"day": DAY})).json()["routines"]
    assert [r["id"] for r in back] == [ONE, TWO]


async def test_the_migration_applies_twice_and_keeps_the_routines(api, db, database_dsn):
    before = (await api.put(f"/routines/{ONE}", json=SHEETS)).json()

    await db.execute("DELETE FROM schema_migrations WHERE version = 59")
    try:
        await run_migrations(database_dsn)
    except asyncpg.PostgresError as exc:
        raise AssertionError("migration 059 is not safe to run twice") from exc

    assert await db.fetchval("SELECT name FROM schema_migrations WHERE version = 59") == "routines"
    assert (await api.get("/routines", params={"day": DAY})).json() == before
