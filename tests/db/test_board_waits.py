"""A wait's `since` on real rows: the card's newest move that is not a session being heard from."""

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.backlog import store as backlog_store
from app.board import live, projects
from app.board import store as board_store

_CLEAR = (
    "DELETE FROM card_events",
    "DELETE FROM agent_session_events",
    "DELETE FROM agent_sessions",
    "DELETE FROM pr_snapshots",
    "DELETE FROM backlog_items",
    "DELETE FROM jobs",
    "DELETE FROM plans",
    "DELETE FROM projects",
)
NOW = datetime.now(UTC).replace(microsecond=0)


def ago(days: int) -> datetime:
    return NOW - timedelta(days=days)


@pytest.fixture
async def db(pool):
    for statement in _CLEAR:
        await pool.execute(statement)
    return pool


async def _step(slug: str = "garden") -> uuid.UUID:
    await projects.create_project(slug=slug, title=slug.title())
    return uuid.UUID((await projects.create_workstream(slug, title="A walk"))["id"])


async def _hand(db, step: uuid.UUID | None, *, updated: datetime, **cols) -> uuid.UUID:
    """An open "Hand steps" card, which waits."""
    base = {
        "type": "planned",
        "status": "shortlisted",
        "title": "Hand steps",
        "fingerprint": f"hand steps {step}",
        "source": "console",
        "workstream_id": step,
        "updated_at": updated,
    } | cols
    marks = ", ".join(f"${i}" for i in range(1, len(base) + 1))
    return await db.fetchval(
        f"INSERT INTO backlog_items ({', '.join(base)}) VALUES ({marks}) RETURNING id",
        *base.values(),
    )


async def _event(db, card: uuid.UUID, when: datetime) -> None:
    await db.execute(
        "INSERT INTO card_events (item_id, at, kind, actor) VALUES ($1, $2, 'started', 'pryce')",
        card,
        when,
    )


async def _heartbeat(db, *, card: uuid.UUID | None = None, branch: str | None = None) -> None:
    await db.execute(
        """
        INSERT INTO agent_sessions (session_id, card_id, branch, started_at, last_heard_at,
                                    meta_ts, meta_seq, state, state_ts, state_seq)
        VALUES ($1, $2, $3, NOW(), NOW(), 0, 0, 'running', 0, 0)
        """,
        uuid.uuid4().hex,
        card,
        branch,
    )


async def _since(slug: str = "garden") -> datetime:
    """The one wait's `since`, the same on the list and the project answers."""
    [listed] = [p for p in await projects.list_projects() if p["slug"] == slug]
    one = await projects.get_project(slug)
    [first], [second] = listed["waits"], one["waits"]
    found = [
        datetime.fromisoformat(e["since"]) if isinstance(e["since"], str) else e["since"]
        for e in (first, second)
    ]
    assert found[0] == found[1]
    return found[0]


async def test_editing_a_note_does_not_move_how_long_it_has_waited(db):
    card = await _hand(db, await _step(), updated=ago(9))
    await _event(db, card, ago(6))
    await backlog_store.update_item(card, note="Bring the long ladder")
    assert await _since() == ago(6)


async def test_a_session_heard_on_the_card_does_not_move_it(db):
    card = await _hand(db, await _step(), updated=ago(9))
    await _event(db, card, ago(6))
    await _heartbeat(db, card=card)
    assert await _since() == ago(6)
    assert (await board_store.last_moves())[card] > ago(1)


async def test_a_session_heard_on_the_cards_branch_does_not_move_it(db):
    card = await _hand(db, await _step(), updated=ago(9), session_branch="feature/x")
    await _event(db, card, ago(6))
    await _heartbeat(db, branch="feature/x")
    assert await _since() == ago(6)


async def test_a_real_move_moves_it(db):
    card = await _hand(db, await _step(), updated=ago(9))
    await _event(db, card, ago(6))
    assert await _since() == ago(6)
    await _event(db, card, ago(2))
    assert await _since() == ago(2)


async def test_a_job_finishing_is_a_real_move(db):
    job = await db.fetchval(
        """
        INSERT INTO jobs (kind, agent, model, profile, title, prompt, status, requested_by,
                          params, meta, created_at, started_at, finished_at)
        VALUES ('code_task', 'claude', 'm', 'change', 'job', 'p', 'failed', 'console',
                $1::jsonb, $1::jsonb, $2, $2, $3)
        RETURNING id
        """,
        json.dumps({}),
        ago(8),
        ago(3),
    )
    await _hand(db, await _step(), updated=ago(9), status="approved", job_id=job)
    assert await _since() == ago(3)


async def test_a_card_with_no_move_but_a_session_counts_from_its_last_update(db):
    card = await _hand(db, await _step(), updated=ago(9))
    await _heartbeat(db, card=card)
    assert await _since() == ago(9)


async def test_the_feed_dates_a_project_row_and_a_loose_row_the_same_way(db):
    homed = await _hand(db, await _step(), updated=ago(9))
    loose = await _hand(db, None, updated=ago(9), fingerprint="loose hand steps")
    for card, when in ((homed, ago(6)), (loose, ago(4))):
        await _event(db, card, when)
        await _heartbeat(db, card=card)
    payload = await live.summary()
    assert payload["degraded"] == []
    found = {
        r["ref"]["card_id"]: (r["act"], datetime.fromisoformat(r["since"]))
        for r in payload["needs_you"]
    }
    assert found == {f"item:{homed}": ("hand", ago(6)), f"item:{loose}": ("hand", ago(4))}
