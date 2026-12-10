"""Card da41e5e8: a memory write records its author, and Sazed's own facts never outrank Pryce's."""

import uuid
from unittest.mock import AsyncMock

import pytest

from app.agent import memory, tools
from app.agent.context import ToolContext

SID = uuid.UUID("dddddddd-dddd-dddd-dddd-dddddddddddd")
FACT = {"fact_type": "preference", "key": "editor", "value": "vim"}
COLUMNS = ("id", "fact_type", "key", "value", "confidence", "source", "created_at", "updated_at")


class FakeConn:
    """One asyncpg connection over a single agent_memory row, recording every statement it runs."""

    def __init__(self, existing: dict | None) -> None:
        self.existing = existing
        self.statements: list[str] = []

    def transaction(self):
        conn = self

        class Transaction:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *exc):
                return False

        return Transaction()

    async def fetchrow(self, sql: str, *args):
        self.statements.append(sql)
        if sql.startswith("SELECT"):
            return self.existing
        if sql.startswith("INSERT INTO agent_memory "):
            fact_type, key, value, confidence, source = args
            return _row(
                fact_type=fact_type, key=key, value=value, confidence=confidence, source=source
            )
        if sql.startswith("UPDATE agent_memory SET last_confirmed"):
            return {**self.existing, "confidence": args[0]}
        value, confidence, source, fact_type, key = args
        return _row(fact_type=fact_type, key=key, value=value, confidence=confidence, source=source)

    async def execute(self, sql: str, *args):
        self.statements.append(sql)

    def updates(self) -> list[str]:
        return [s for s in self.statements if s.startswith("UPDATE")]


class FakePool:
    def __init__(self, existing: dict | None) -> None:
        self.conn = FakeConn(existing)

    def acquire(self):
        pool = self

        class Acquired:
            async def __aenter__(self):
                return pool.conn

            async def __aexit__(self, *exc):
                return False

        return Acquired()


def _row(**over) -> dict:
    base = {
        "id": 1,
        "fact_type": "preference",
        "key": "editor",
        "value": "emacs",
        "confidence": 1.0,
        "source": "user_explicit",
        "created_at": "2026-12-01T00:00:00Z",
        "updated_at": "2026-12-01T00:00:00Z",
        "valid_from": "2026-12-01T00:00:00Z",
        "last_confirmed": "2026-12-01T00:00:00Z",
    }
    return base | over


def _pool(monkeypatch, existing: dict | None) -> FakePool:
    pool = FakePool(existing)
    monkeypatch.setattr(memory, "get_pool", lambda: pool)
    return pool


@pytest.fixture
def upsert(monkeypatch) -> AsyncMock:
    mock = AsyncMock(return_value={**FACT})
    monkeypatch.setattr(tools, "upsert_fact", mock)
    return mock


@pytest.mark.parametrize(
    ("ctx", "source"),
    [
        (ToolContext("chat", str(SID), None, True), "user_explicit"),
        (ToolContext("think", str(SID), "run-1", False), "think"),
        (ToolContext("automation", str(SID), "run-1", False), "automation"),
    ],
    ids=["chat", "think", "automation"],
)
async def test_memory_update_writes_the_callers_name_as_the_source(upsert, ctx, source):
    """Only a chat write is user_explicit; think and automation write their own actor name."""
    result = await tools.execute_tool("memory_update", FACT, ctx)
    assert result.status == "success"
    upsert.assert_awaited_once()
    assert upsert.await_args.kwargs["source"] == source
    assert upsert.await_args.kwargs["key"] == "editor"
    assert upsert.await_args.kwargs["value"] == "vim"


@pytest.mark.parametrize("author", ["think", "automation", "reflection:abc"])
@pytest.mark.parametrize("held_by", ["user_explicit", "api"])
@pytest.mark.parametrize("held_confidence", [0.3, 1.0])
async def test_a_sazed_write_never_overrides_his_fact(
    monkeypatch, author, held_by, held_confidence
):
    """A different value from think, automation or reflection leaves his fact and runs no UPDATE."""
    existing = _row(source=held_by, confidence=held_confidence)
    pool = _pool(monkeypatch, existing)
    fact = await memory.upsert_fact("preference", "editor", "vim", confidence=1.0, source=author)
    assert fact == {k: existing[k] for k in COLUMNS}
    assert pool.conn.updates() == []
    assert not any("agent_memory_history" in s for s in pool.conn.statements)


@pytest.mark.parametrize("author", ["think", "automation", "reflection:abc"])
async def test_a_sazed_write_of_the_same_value_as_his_fact_is_still_fine(monkeypatch, author):
    """An identical value confirms his fact and does not change its source."""
    pool = _pool(monkeypatch, _row(value="vim", source="user_explicit", confidence=0.5))
    fact = await memory.upsert_fact("preference", "editor", "vim", confidence=1.0, source=author)
    assert (fact["value"], fact["confidence"]) == ("vim", 1.0)
    assert [u for u in pool.conn.updates() if "source = $" in u] == []


@pytest.mark.parametrize("held_by", ["think", "automation"])
async def test_his_explicit_write_still_wins_over_a_sazed_fact(monkeypatch, held_by):
    """A user_explicit write replaces a think or automation fact whatever the confidences."""
    pool = _pool(monkeypatch, _row(source=held_by, confidence=1.0))
    fact = await memory.upsert_fact(
        "preference", "editor", "vim", confidence=0.5, source="user_explicit"
    )
    assert (fact["value"], fact["source"]) == ("vim", "user_explicit")
    assert len(pool.conn.updates()) == 1
    assert any("agent_memory_history" in s for s in pool.conn.statements)


async def test_a_sazed_fact_with_higher_confidence_still_replaces_another_sazed_fact(monkeypatch):
    """Only user_explicit and api facts are protected: think over a reflection fact still wins."""
    pool = _pool(monkeypatch, _row(source="reflection:abc", confidence=0.6))
    fact = await memory.upsert_fact("preference", "editor", "vim", confidence=1.0, source="think")
    assert (fact["value"], fact["source"]) == ("vim", "think")
    assert len(pool.conn.updates()) == 1


async def test_a_new_fact_is_stored_with_its_authors_source(monkeypatch):
    """With no existing fact, a think write is inserted with source think."""
    pool = _pool(monkeypatch, None)
    fact = await memory.upsert_fact("preference", "editor", "vim", confidence=1.0, source="think")
    assert fact["source"] == "think"
    assert pool.conn.updates() == []


@pytest.mark.parametrize("held_by", ["think", "automation", "reflection:abc"])
@pytest.mark.parametrize("owner", ["user_explicit", "api"])
async def test_his_restating_a_sazed_fact_makes_it_his(monkeypatch, held_by, owner):
    """The same value from user_explicit or api takes the fact over, so Sazed can no longer change it."""
    pool = _pool(monkeypatch, _row(value="vim", source=held_by, confidence=0.5))
    await memory.upsert_fact("preference", "editor", "vim", confidence=1.0, source=owner)
    [update] = pool.conn.updates()
    assert "source = $2" in update
