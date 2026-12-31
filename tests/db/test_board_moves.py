"""board.store.last_moves and projects' plan saves and tier on Postgres: the SQL the board reads."""

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.board import projects
from app.board import store as board_store

T0 = datetime(2026, 11, 1, 12, tzinfo=UTC)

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


def at(days: int) -> datetime:
    return T0 + timedelta(days=days)


@pytest.fixture
async def db(pool):
    for statement in _CLEAR:
        await pool.execute(statement)
    return pool


async def _insert(pool, table: str, **cols) -> uuid.UUID:
    marks = ", ".join(f"${i}" for i in range(1, len(cols) + 1))
    return await pool.fetchval(
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({marks}) RETURNING id", *cols.values()
    )


async def _card(pool, status="approved", **cols) -> uuid.UUID:
    base = {
        "type": "planned",
        "status": status,
        "title": "A card",
        "fingerprint": "a card",
        "source": "console",
    }
    return await _insert(pool, "backlog_items", **(base | cols))


async def _job(pool, created, *, parent=None, started=None, finished=None, params=None, meta=None):
    return await pool.fetchval(
        """
        INSERT INTO jobs (kind, agent, model, profile, title, prompt, status, requested_by,
                          parent_id, params, meta, created_at, started_at, finished_at)
        VALUES ('code_task', 'claude', 'm', 'change', 'job', 'p', 'succeeded', 'console',
                $1, $2::jsonb, $3::jsonb, $4, $5, $6)
        RETURNING id
        """,
        parent,
        json.dumps(params or {}),
        json.dumps(meta or {}),
        created,
        started,
        finished,
    )


async def _event(pool, card, when) -> None:
    await pool.execute(
        "INSERT INTO card_events (item_id, at, kind, actor) VALUES ($1, $2, 'started', 'pryce')",
        card,
        when,
    )


async def _session(pool, heard, *, card_id=None, branch=None) -> None:
    await pool.execute(
        """
        INSERT INTO agent_sessions (session_id, card_id, branch, started_at, last_heard_at,
                                    meta_ts, meta_seq, state, state_ts, state_seq)
        VALUES ($1, $2, $3, $4, $4, 0, 0, 'running', 0, 0)
        """,
        uuid.uuid4().hex,
        card_id,
        branch,
        heard,
    )


async def _snapshot(pool, repo, number, *, merged_at=None, fetched_at=None) -> None:
    await pool.execute(
        "INSERT INTO pr_snapshots (repo, number, state, merged_at, fetched_at)"
        " VALUES ($1, $2, 'merged', $3, $4)",
        repo,
        number,
        merged_at,
        fetched_at,
    )


async def test_a_card_event_is_a_move(db):
    card = await _card(db)
    await _event(db, card, at(1))
    await _event(db, card, at(3))
    assert (await board_store.last_moves())[card] == at(3)


@pytest.mark.parametrize("status", ["approved", "done"])
async def test_decided_at_moves_an_approved_or_done_card(db, status):
    card = await _card(db, status, decided_at=at(4))
    assert (await board_store.last_moves())[card] == at(4)


@pytest.mark.parametrize(
    "kind", ["pr_link_ambiguous", "merge_sent", "merge_unsent", "merge_refused"]
)
async def test_an_ambiguous_link_or_a_merge_that_was_not_made_is_not_a_move(db, kind):
    card = await _card(db)
    await _event(db, card, at(1))
    await db.execute(
        "INSERT INTO card_events (item_id, at, kind, actor) VALUES ($1, $2, $3, 'sazed:github')",
        card,
        at(5),
        kind,
    )
    assert (await board_store.last_moves())[card] == at(1)


async def test_decided_at_does_not_move_a_card_that_is_back_in_the_inbox(db):
    card = await _card(db, "new", decided_at=at(4))
    assert card not in await board_store.last_moves()


@pytest.mark.parametrize(
    ("child", "expected"),
    [
        pytest.param({"created": at(3)}, at(3), id="created"),
        pytest.param({"created": at(2), "started": at(5)}, at(5), id="started"),
        pytest.param({"created": at(2), "started": at(5), "finished": at(7)}, at(7), id="finished"),
    ],
)
async def test_a_follow_up_job_in_the_chain_moves_the_card(db, child, expected):
    root = await _job(db, at(1))
    await _job(
        db,
        child["created"],
        parent=root,
        started=child.get("started"),
        finished=child.get("finished"),
    )
    card = await _card(db, job_id=root)
    assert (await board_store.last_moves())[card] == expected


async def test_a_merged_pr_on_the_card_itself_moves_it(db):
    card = await _card(db, pr_repo="Owner/Repo", pr_number=7)
    await _snapshot(db, "owner/repo", 7, merged_at=at(9))
    assert (await board_store.last_moves())[card] == at(9)


async def test_a_merged_pr_named_by_the_job_chain_moves_the_card(db):
    """The root job holds the repo, a follow-up holds the PR number, and a bad number is skipped."""
    root = await _job(db, at(1), params={"repo": "Owner/Repo"}, meta={"pr_number": "abc"})
    await _job(db, at(2), parent=root, meta={"pr_number": 12})
    card = await _card(db, job_id=root)
    await _snapshot(db, "owner/repo", 12, merged_at=at(9))
    await _snapshot(db, "owner/repo", 13, merged_at=at(20))
    assert (await board_store.last_moves())[card] == at(9)


async def test_a_session_on_the_card_moves_it(db):
    card = await _card(db)
    await _session(db, at(6), card_id=card)
    assert (await board_store.last_moves())[card] == at(6)


async def test_a_session_on_the_cards_branch_moves_it(db):
    card = await _card(db, session_branch="feature/x")
    await _session(db, at(6), branch="feature/x")
    await _session(db, at(8), branch="feature/y")
    assert (await board_store.last_moves())[card] == at(6)


@pytest.mark.parametrize("branch", ["main", "master"])
async def test_a_session_on_main_or_master_never_moves_a_card(db, branch):
    card = await _card(db, session_branch=branch)
    await _session(db, at(6), branch=branch)
    assert card not in await board_store.last_moves()


async def test_card_updated_at_and_pr_fetched_at_do_not_move_a_card(db):
    card = await _card(db, updated_at=at(50), pr_repo="owner/repo", pr_number=7)
    await _event(db, card, at(2))
    await _snapshot(db, "owner/repo", 7, fetched_at=at(60))
    assert (await board_store.last_moves())[card] == at(2)


async def test_a_card_with_no_moves_is_absent(db):
    card = await _card(db, "new")
    assert card not in await board_store.last_moves()


@pytest.mark.parametrize("status", ["dismissed", "parked", "stale"])
async def test_an_off_board_card_is_absent(db, status):
    card = await _card(db, status, decided_at=at(4))
    await _event(db, card, at(2))
    assert card not in await board_store.last_moves()


async def test_a_plan_save_is_the_newest_version_of_the_projects_plans(db):
    project = await _insert(db, "projects", slug="p", title="P")
    other = await _insert(db, "projects", slug="q", title="Q")
    plan = await _insert(db, "plans", slug="plan-a", title="A", project_id=project)
    unowned = await _insert(db, "plans", slug="plan-b", title="B")
    for owner, version, when in ((plan, 1, at(1)), (plan, 2, at(5)), (unowned, 1, at(30))):
        await db.execute(
            "INSERT INTO plan_versions (plan_id, version, body, author, reason, created_at)"
            " VALUES ($1, $2, 'b', 'pryce', 'r', $3)",
            owner,
            version,
            when,
        )
    assert await projects._plan_saves([project, other]) == {project: at(5)}


async def test_a_project_read_carries_tier_and_last_activity(db):
    now = datetime.now(UTC).replace(microsecond=0)
    old = now - timedelta(days=60)
    moved = now - timedelta(days=1)
    live = await _insert(db, "projects", slug="live", title="Live", created_at=old)
    await _insert(db, "projects", slug="quiet", title="Quiet", created_at=old)
    await _insert(db, "projects", slug="away", title="Away", created_at=old, state="paused")
    step = await _insert(db, "workstreams", project_id=live, title="Step", position=1)
    card = await _card(db, "new", workstream_id=step)
    await _event(db, card, moved)

    found = {p["slug"]: p for p in await projects.list_projects()}
    assert (found["live"]["tier"], found["live"]["last_activity_at"]) == ("active", moved)
    assert (found["quiet"]["tier"], found["quiet"]["last_activity_at"]) == ("parked", old)
    assert found["away"]["tier"] is None

    one = await projects.get_project("live")
    assert (one["tier"], one["last_activity_at"]) == ("active", moved)


async def test_the_board_read_carries_moved_at_tier_ready_and_next_ready(db):
    now = datetime.now(UTC).replace(microsecond=0)
    old = now - timedelta(days=60)
    moved = now - timedelta(days=1)
    live = await _insert(db, "projects", slug="live", title="Live", created_at=old)
    quiet = await _insert(db, "projects", slug="quiet", title="Quiet", created_at=old)
    first = await _insert(db, "workstreams", project_id=live, title="First", position=1)
    second = await _insert(db, "workstreams", project_id=live, title="Second", position=2)
    shelved = await _insert(db, "workstreams", project_id=quiet, title="Shelved", position=1)
    current = await _card(db, "new", workstream_id=first, title="current")
    await _card(db, "new", workstream_id=second, title="later")
    await _card(db, "new", workstream_id=shelved, title="parked")
    await _card(db, "shortlisted", title="loose")
    await _event(db, current, moved)

    out = await projects.board()

    got = {c["title"]: (c["tier"], c["ready"], c["moved_at"]) for c in out["cards"]}
    assert got == {
        "current": ("active", True, moved),
        "later": ("active", False, None),
        "parked": ("parked", False, None),
        "loose": (None, True, None),
    }
    assert (out["counts"]["next"], out["next_ready"]) == (4, 2)
