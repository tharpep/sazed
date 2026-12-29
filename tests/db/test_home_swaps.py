"""Home's swapped priorities on Postgres: the day's order, repeats, undo and migration 058."""

import asyncio
import uuid
from datetime import UTC, date, datetime, timedelta

import asyncpg
import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from app.migrations import run_migrations
from app.routers import home as home_router

DAY = date(2026, 12, 29)
NEXT_DAY = date(2026, 12, 30)
NOON = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
SECOND = timedelta(seconds=1)


@pytest.fixture
async def db(pool):
    await pool.execute("DELETE FROM home_swaps")
    return pool


@pytest_asyncio.fixture
async def api(db):
    app = FastAPI()
    app.include_router(home_router.router, prefix="/home")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


def _id(n: int) -> uuid.UUID:
    return uuid.UUID(int=n)


async def _insert(pool, n: int, at: datetime, *, day: date = DAY) -> str:
    """A swap with a chosen id and time, whose keys sort against the id so no index breaks a tie."""
    await pool.execute(
        "INSERT INTO home_swaps (id, day, out_key, in_key, at) VALUES ($1, $2, $3, $4, $5)",
        _id(n),
        day,
        f"task:out-{10 - n}",
        f"task:in-{10 - n}",
        at,
    )
    return str(_id(n))


async def _post(api, out_key: str, in_key: str, day: date = DAY) -> httpx.Response:
    body = {"day": day.isoformat(), "out_key": out_key, "in_key": in_key}
    return await api.post("/home/swaps", json=body)


async def _listed(api, day: date = DAY) -> list[dict]:
    resp = await api.get("/home/swaps", params={"day": day.isoformat()})
    assert resp.status_code == 200
    return resp.json()["swaps"]


async def _ids(api, day: date = DAY) -> list[str]:
    return [s["id"] for s in await _listed(api, day)]


async def _undo(api, swap_id: str) -> int:
    return (await api.delete(f"/home/swaps/{swap_id}")).status_code


async def _stored(pool) -> list[tuple]:
    rows = await pool.fetch("SELECT id, day, out_key, in_key, at FROM home_swaps ORDER BY id")
    return [(r["id"], r["day"], r["out_key"], r["in_key"], r["at"]) for r in rows]


async def test_a_day_lists_only_its_own_swaps(api):
    today = (await _post(api, "task:1", "task:2")).json()
    tomorrow = (await _post(api, "event:1", "event:2", NEXT_DAY)).json()

    assert await _listed(api) == [today]
    assert await _listed(api, NEXT_DAY) == [tomorrow]
    assert await _listed(api, date(2026, 12, 28)) == []


async def test_a_posted_swap_is_stored_as_it_is_answered(api, db):
    swap = (await _post(api, "task:1", "task:2")).json()

    [(swap_id, day, out_key, in_key, at)] = await _stored(db)
    assert (str(swap_id), day, out_key, in_key) == (swap["id"], DAY, "task:1", "task:2")
    assert at == datetime.fromisoformat(swap["at"])


async def test_a_day_lists_oldest_first_and_breaks_a_shared_time_by_id(api, db):
    third = await _insert(db, 3, NOON)
    second = await _insert(db, 2, NOON)
    latest = await _insert(db, 1, NOON + SECOND)
    oldest = await _insert(db, 9, NOON - SECOND)

    assert await _ids(api) == [oldest, second, third, latest]


async def test_a_repeat_returns_the_stored_row(api, db):
    first = await _post(api, "task:1", "task:2")
    before = await _stored(db)

    again = await _post(api, "task:1", "task:2")

    assert (again.status_code, again.json()) == (200, first.json())
    assert await _stored(db) == before


async def test_two_taps_at_once_store_one_swap(api, db):
    one, two = await asyncio.gather(_post(api, "task:1", "task:2"), _post(api, "task:1", "task:2"))

    assert (one.status_code, two.status_code) == (200, 200)
    assert one.json() == two.json()
    assert len(await _stored(db)) == 1


async def test_a_conflicting_repeat_is_409_and_leaves_the_row(api, db):
    await _post(api, "task:1", "task:2")
    before = await _stored(db)

    assert (await _post(api, "task:1", "task:3")).status_code == 409
    assert await _stored(db) == before


async def test_a_priority_replaces_only_one_other_a_day(api, db):
    first = (await _post(api, "task:1", "task:4")).json()

    assert (await _post(api, "task:2", "task:4")).status_code == 409
    assert (await _post(api, "task:2", "task:4", NEXT_DAY)).status_code == 200
    assert await _listed(api) == [first]


async def test_two_devices_reaching_for_the_same_one_at_once_leave_one_swap(api):
    answers = await asyncio.gather(_post(api, "task:1", "task:4"), _post(api, "task:2", "task:4"))

    assert sorted(a.status_code for a in answers) == [200, 409]
    assert len(await _listed(api)) == 1


async def test_the_table_holds_one_swap_per_day_and_out_key(db):
    insert = "INSERT INTO home_swaps (day, out_key, in_key) VALUES ($1, $2, $3)"
    await db.execute(insert, DAY, "task:1", "task:2")
    await db.execute(insert, NEXT_DAY, "task:1", "task:3")

    with pytest.raises(asyncpg.UniqueViolationError):
        await db.execute(insert, DAY, "task:1", "task:4")


async def test_only_the_newest_swap_of_a_day_can_be_undone(api):
    ids = [(await _post(api, f"task:{n}", f"task:{n + 1}")).json()["id"] for n in (1, 2, 3)]

    assert [await _undo(api, ids[0]), await _undo(api, ids[1])] == [409, 409]
    assert await _ids(api) == ids
    assert await _undo(api, ids[2]) == 204
    assert await _ids(api) == ids[:2]
    assert await _undo(api, ids[1]) == 204
    assert await _ids(api) == ids[:1]


async def test_the_newest_swap_is_the_last_one_listed(api, db):
    lower = await _insert(db, 2, NOON)
    higher = await _insert(db, 3, NOON)
    newest = await _insert(db, 1, NOON + SECOND)

    assert [await _undo(api, lower), await _undo(api, higher)] == [409, 409]
    assert await _undo(api, newest) == 204
    assert await _undo(api, lower) == 409
    assert await _undo(api, higher) == 204
    assert await _ids(api) == [lower]


async def test_undoing_one_day_leaves_another_day_alone(api, db):
    older_day = await _insert(db, 1, NOON)
    other = await _insert(db, 2, NOON + SECOND, day=NEXT_DAY)

    assert await _undo(api, older_day) == 204
    assert await _ids(api) == []
    assert await _ids(api, NEXT_DAY) == [other]


async def test_an_undone_swap_can_be_made_again_with_another_in_key(api):
    swap = (await _post(api, "task:1", "task:2")).json()
    assert await _undo(api, swap["id"]) == 204

    again = await _post(api, "task:1", "task:3")

    assert (again.status_code, again.json()["in_key"]) == (200, "task:3")


async def test_an_unknown_id_is_404(api, db):
    await _insert(db, 1, NOON)

    assert await _undo(api, str(_id(2))) == 404
    assert len(await _stored(db)) == 1


async def test_the_table_has_the_columns_and_the_default_time(db):
    found = await db.fetch(
        "SELECT column_name, data_type FROM information_schema.columns"
        " WHERE table_name = 'home_swaps'"
    )
    assert {r["column_name"]: r["data_type"] for r in found} == {
        "id": "uuid",
        "day": "date",
        "out_key": "text",
        "in_key": "text",
        "at": "timestamp with time zone",
    }
    default = await db.fetchval(
        "SELECT column_default FROM information_schema.columns"
        " WHERE table_name = 'home_swaps' AND column_name = 'at'"
    )
    assert default == "now()"


async def test_the_migration_applies_twice_and_keeps_the_swaps(db, database_dsn):
    await _insert(db, 1, NOON)
    before = await _stored(db)

    await db.execute("DELETE FROM schema_migrations WHERE version = 58")
    try:
        await run_migrations(database_dsn)
    except asyncpg.PostgresError as exc:
        raise AssertionError("migration 058 is not safe to run twice") from exc

    assert await db.fetchval("SELECT name FROM schema_migrations WHERE version = 58") == (
        "home_swaps"
    )
    assert await _stored(db) == before
