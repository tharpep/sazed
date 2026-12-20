"""Every migration applies on an empty database, and a second apply changes nothing."""

import asyncpg
import pytest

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


async def test_the_record_columns_exist_and_their_migration_applies_twice(pool, database_dsn):
    """Migration 053 adds four nullable columns to change_record and can run a second time."""
    wanted = ["target", "effect", "undo_of", "level"]
    found = await pool.fetch(
        "SELECT column_name, data_type, is_nullable FROM information_schema.columns"
        " WHERE table_name = 'change_record' AND column_name = ANY($1::text[])",
        wanted,
    )
    assert {r["column_name"]: (r["data_type"], r["is_nullable"]) for r in found} == {
        "target": ("text", "YES"),
        "effect": ("text", "YES"),
        "undo_of": ("bigint", "YES"),
        "level": ("text", "YES"),
    }

    await pool.execute("DELETE FROM schema_migrations WHERE version = 53")
    try:
        await run_migrations(database_dsn)
    except asyncpg.PostgresError as exc:
        raise AssertionError("migration 053 is not safe to run twice") from exc
    assert 53 in {r[0] for r in await _recorded(pool)}


async def test_the_undo_column_and_its_one_live_undo_index_exist_and_apply_twice(
    pool, database_dsn
):
    """Migration 056 adds a nullable JSONB undo, and a row has at most one checked or done undo."""
    column = await pool.fetchrow(
        "SELECT data_type, is_nullable FROM information_schema.columns"
        " WHERE table_name = 'change_record' AND column_name = 'undo'"
    )
    assert (column["data_type"], column["is_nullable"]) == ("jsonb", "YES")

    insert = (
        "INSERT INTO change_record (actor, interactive, tool, status, undo_of)"
        " VALUES ('console', true, 'vault_unfile_note', $2, $1)"
    )
    filed = await pool.fetchval(
        "INSERT INTO change_record (actor, interactive, tool, status)"
        " VALUES ('automation', false, 'vault_file_note', 'done') RETURNING id"
    )
    await pool.execute(insert, filed, "failed")
    await pool.execute(insert, filed, "held")
    await pool.execute(insert, filed, "checked")
    with pytest.raises(asyncpg.UniqueViolationError):
        await pool.execute(insert, filed, "done")
    with pytest.raises(asyncpg.UniqueViolationError):
        await pool.execute(insert, filed, "checked")

    await pool.execute("DELETE FROM schema_migrations WHERE version = 56")
    try:
        await run_migrations(database_dsn)
    except asyncpg.PostgresError as exc:
        raise AssertionError("migration 056 is not safe to run twice") from exc
    assert 56 in {r[0] for r in await _recorded(pool)}


async def test_the_target_version_column_exists_and_survives_a_second_apply(pool, database_dsn):
    """Migration 056 adds change_record.target_version as nullable text and can run twice."""
    query = (
        "SELECT data_type, is_nullable FROM information_schema.columns"
        " WHERE table_name = 'change_record' AND column_name = 'target_version'"
    )
    column = await pool.fetchrow(query)
    assert (column["data_type"], column["is_nullable"]) == ("text", "YES")

    await pool.execute("DELETE FROM schema_migrations WHERE version = 56")
    try:
        await run_migrations(database_dsn)
    except asyncpg.PostgresError as exc:
        raise AssertionError("migration 056 is not safe to run twice") from exc
    assert dict(await pool.fetchrow(query)) == dict(column)
