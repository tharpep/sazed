"""The live board's session SQL on Postgres: ended sessions' names and the stretch of work."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.sessions import service, store

NOW = datetime.now(UTC)

_CLEAR = (
    "DELETE FROM card_events",
    "DELETE FROM agent_session_events",
    "DELETE FROM agent_sessions",
    "DELETE FROM backlog_items",
)


@pytest.fixture
async def db(pool):
    for statement in _CLEAR:
        await pool.execute(statement)
    return pool


async def _card(pool, title, *, branch=None, status="approved") -> uuid.UUID:
    return await pool.fetchval(
        "INSERT INTO backlog_items (type, status, title, fingerprint, source, session_branch)"
        " VALUES ('planned', $1, $2, $2, 'console', $3) RETURNING id",
        status,
        title,
        branch,
    )


async def _ended(pool, *, card_id=None, branch=None, ago=timedelta(hours=1)) -> str:
    session_id = uuid.uuid4().hex
    await pool.execute(
        """
        INSERT INTO agent_sessions (session_id, card_id, branch, started_at, last_heard_at,
                                    ended_at, meta_ts, meta_seq, state, state_ts, state_seq)
        VALUES ($1, $2, $3, $4, $4, $4, 0, 0, 'ended', 0, 0)
        """,
        session_id,
        card_id,
        branch,
        NOW - ago,
    )
    return session_id


async def _titles() -> dict[str, str | None]:
    return {r["session_id"]: r["card_title"] for r in await store.ended_since(24)}


async def test_an_ended_session_takes_the_title_of_the_card_it_names_even_when_closed(db):
    named = await _card(db, "The named card", status="done")
    await _card(db, "Another card on the branch", branch="feature/x")
    session = await _ended(db, card_id=named, branch="feature/x")

    assert await _titles() == {session: "The named card"}


async def test_an_ended_session_takes_the_title_of_the_only_card_on_its_branch(db):
    await _card(db, "Alone on its branch", branch="feature/one")
    await _card(db, "First of two", branch="feature/two")
    await _card(db, "Second of two", branch="feature/two")
    await _card(db, "Wrongly on main", branch="main")
    one = await _ended(db, branch="feature/one")
    two = await _ended(db, branch="feature/two")
    main = await _ended(db, branch="main")
    bare = await _ended(db)

    assert await _titles() == {one: "Alone on its branch", two: None, main: None, bare: None}


async def test_the_open_card_names_a_branch_it_shares_with_a_closed_one(db):
    await _card(db, "Shipped first", branch="feature/x", status="done")
    await _card(db, "Still open", branch="feature/x")
    await _card(db, "Closed once", branch="feature/y", status="done")
    await _card(db, "Closed twice", branch="feature/y", status="dismissed")
    shared = await _ended(db, branch="feature/x")
    closed = await _ended(db, branch="feature/y")

    assert await _titles() == {shared: "Still open", closed: None}


async def test_a_session_that_ended_before_the_window_is_left_out(db):
    await _ended(db, ago=timedelta(hours=25))

    assert await _titles() == {}


async def test_a_stretch_of_work_survives_later_batches_and_restarts_after_a_long_gap(db):
    began = NOW.timestamp() - 7200

    async def since_after(seq, offset, kind="prompt", **fields):
        event = {"session_id": "s1", "ts": began + offset, "seq": seq, "kind": kind}
        await service.ingest([event | fields])
        return (await store.get("s1"))["working_since"].timestamp()

    assert await since_after(0, 0) == pytest.approx(began)
    assert await since_after(1, 600) == pytest.approx(began)
    assert await since_after(2, 610, "agent_stop", agent_id="a1") == pytest.approx(began)
    assert await since_after(3, 3600) == pytest.approx(began + 3600)
