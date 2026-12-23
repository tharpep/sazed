"""Startup: a failed migration stops the app, so /health never answers and the deploy rolls back."""

import pytest

from app import db
from app.config import settings


async def test_a_failed_migration_stops_startup_before_the_pool_opens(monkeypatch):
    async def broken(dsn):
        raise RuntimeError("migration 057 failed")

    async def opened(**_):
        pytest.fail("the pool opened on a half-applied schema")

    monkeypatch.setattr(settings, "database_url", "postgresql+asyncpg://unused")
    monkeypatch.setattr(db, "_pool", None)
    monkeypatch.setattr(db, "run_migrations", broken)
    monkeypatch.setattr(db.asyncpg, "create_pool", opened)

    with pytest.raises(RuntimeError, match="migration 057 failed"):
        await db.init_pool()
    assert db._pool is None
