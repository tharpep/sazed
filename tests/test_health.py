"""The health route: ok, not_configured, and 503 when the database fails, hangs or never opened."""

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db
from app.config import settings
from app.routers import health


class Conn:
    def __init__(self):
        self.calls = []
        self.error = None

    async def fetchval(self, sql, timeout=None):
        self.calls.append((sql, timeout))
        if self.error:
            raise self.error
        return 1


class Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *_):
        return False


class Pool:
    def __init__(self):
        self.conn = Conn()

    def acquire(self, timeout=None):
        return Acquire(self.conn)


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(health.router)
    return TestClient(app)


@pytest.fixture
def pool(monkeypatch):
    fake = Pool()
    monkeypatch.setattr(settings, "database_url", "postgresql://unused")
    monkeypatch.setattr(db, "_pool", fake)
    return fake


def test_not_configured_without_a_database_url(client, monkeypatch):
    monkeypatch.setattr(settings, "database_url", "")
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "service": "sazed", "db": "not_configured"}


def test_ok_when_the_ping_succeeds(client, pool):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "service": "sazed", "db": "ok"}
    assert pool.conn.calls == [("SELECT 1", health.PING_STEP_SECONDS)]


def test_503_when_the_ping_raises(client, pool):
    pool.conn.error = ConnectionError("database went away")
    resp = client.get("/health")
    assert resp.status_code == 503
    assert resp.json() == {"status": "error", "service": "sazed", "db": "error"}


def test_acquire_query_and_release_fit_inside_the_deploys_limit():
    deploy_curl_limit_seconds = 5
    assert 3 * health.PING_STEP_SECONDS < deploy_curl_limit_seconds


@pytest.mark.parametrize("step", ["acquire", "query"])
def test_503_when_the_database_hangs(client, pool, monkeypatch, step):
    limits = []

    async def hang(*_, timeout=None):
        limits.append(timeout)
        await asyncio.wait_for(asyncio.Event().wait(), timeout or 0.01)

    class HangingAcquire:
        def __init__(self, timeout=None):
            self.timeout = timeout

        async def __aenter__(self):
            await hang(timeout=self.timeout)

        async def __aexit__(self, *_):
            return False

    monkeypatch.setattr(health, "PING_STEP_SECONDS", 0.01)
    if step == "acquire":
        monkeypatch.setattr(pool, "acquire", HangingAcquire)
    else:
        monkeypatch.setattr(pool.conn, "fetchval", hang)
    assert client.get("/health").status_code == 503
    assert limits == [0.01]


def test_503_when_the_pool_was_never_created(client, pool, monkeypatch):
    monkeypatch.setattr(db, "_pool", None)
    assert client.get("/health").status_code == 503
