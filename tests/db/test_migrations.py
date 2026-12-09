"""Every migration applies on an empty database, and a second apply changes nothing."""

import asyncpg

from app.migrations import _discover, run_migrations


async def _recorded(pool) -> list[tuple[int, str, object]]:
    rows = await pool.fetch("SELECT version, name, applied_at FROM schema_migrations ORDER BY 1")
    return [(r["version"], r["name"], r["applied_at"]) for r in rows]


async def test_every_migration_file_is_recorded_as_applied(pool):
    recorded = [(v, n) for v, n, _ in await _recorded(pool)]
    assert recorded == [(v, n) for v, n, _ in _discover()]


async def test_a_second_run_applies_nothing(pool, database_dsn):
    before = await _recorded(pool)
    await run_migrations(database_dsn)
    assert await _recorded(pool) == before


async def test_the_latest_migration_applies_twice_without_error(pool, database_dsn):
    version, name, _ = _discover()[-1]
    await pool.execute("DELETE FROM schema_migrations WHERE version = $1", version)
    try:
        await run_migrations(database_dsn)
    except asyncpg.PostgresError as exc:
        raise AssertionError(f"migration {version:03d}_{name} is not safe to run twice") from exc
    assert version in {r[0] for r in await _recorded(pool)}
