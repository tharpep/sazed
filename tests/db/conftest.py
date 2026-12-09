"""Tests that need a real Postgres. TEST_DATABASE_URL names a server whose role may CREATE
DATABASE; the session makes a fresh database on it, applies every migration through the repo's
runner, and drops it at the end. Without the variable these tests skip."""

import asyncio
import os
import uuid
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest
import pytest_asyncio

from app import db
from app.migrations import run_migrations

ENV_VAR = "TEST_DATABASE_URL"

_RESET = (
    "TRUNCATE dispatch_rows, dispatch_plans, dispatch_heartbeats, change_record"
    " RESTART IDENTITY CASCADE"
)


def pytest_configure(config):
    config.addinivalue_line("markers", "db: needs a real Postgres (TEST_DATABASE_URL)")


def pytest_collection_modifyitems(items):
    for item in items:
        if "tests/db/" in item.nodeid.replace("\\", "/"):
            item.add_marker(pytest.mark.db)


def _plain(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://")


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


@pytest.fixture(scope="session")
def database_dsn():
    """The DSN of a fresh database with every migration applied."""
    url = os.environ.get(ENV_VAR)
    if not url:
        pytest.skip(f"{ENV_VAR} is not set")
    admin = _plain(url)
    name = f"sazed_test_{uuid.uuid4().hex[:12]}"
    parts = urlsplit(admin)
    dsn = urlunsplit(parts._replace(path=f"/{name}"))

    async def create():
        conn = await asyncpg.connect(admin)
        try:
            await conn.execute(f'CREATE DATABASE "{name}"')
        finally:
            await conn.close()
        await run_migrations(dsn)

    async def drop():
        conn = await asyncpg.connect(admin)
        try:
            await conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        finally:
            await conn.close()

    _run(create())
    try:
        yield dsn
    finally:
        _run(drop())


@pytest_asyncio.fixture
async def pool(database_dsn, monkeypatch):
    """app.db's pool on the migrated database, with the tables the tests write emptied first."""
    created = await asyncpg.create_pool(dsn=database_dsn, min_size=1, max_size=4)
    monkeypatch.setattr(db, "_pool", created)
    await created.execute(_RESET)
    try:
        yield created
    finally:
        await created.close()
