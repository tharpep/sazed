"""Project rollups: workstream statuses and progress come from cards, never stored state."""

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.board import projects, rollup
from app.board import store as board_store


def _ws(position, state="open", depends_on=()):
    return {
        "id": uuid.uuid4(),
        "title": f"Step {position}",
        "summary": "",
        "position": position,
        "state": state,
        "depends_on": list(depends_on),
    }


def _cards(*stages):
    return [{"id": f"item:{i}", "stage": s} for i, s in enumerate(stages)]


NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


def _project(state="active"):
    now = datetime.now(UTC)
    return {
        "id": uuid.uuid4(),
        "slug": "agent-stack",
        "title": "Agent stack",
        "summary": "",
        "state": state,
        "rank": 1,
        "repos": [],
        "plan": None,
        "latest_update": None,
        "latest_update_at": None,
        "updated_at": now,
        "created_at": now,
    }


def _rolled(row, steps, *, now=None, plan_saved_at=None, card_moves=()):
    return rollup.project(
        row, steps, now or datetime.now(UTC), plan_saved_at=plan_saved_at, card_moves=card_moves
    )


def test_first_open_unblocked_step_is_next_and_the_rest_are_planned():
    rows = [_ws(1, "done"), _ws(2), _ws(3)]
    steps = rollup.workstreams(rows, {})
    assert [s["status"] for s in steps] == ["done", "next", "planned"]


def test_cards_waiting_on_pryce_outrank_cards_in_flight():
    rows = [_ws(1)]
    steps = rollup.workstreams(rows, {str(rows[0]["id"]): _cards("doing", "needs_me")})
    assert steps[0]["status"] == "needs_me"


def test_a_step_waiting_on_an_open_dependency_is_blocked_and_never_next():
    first = _ws(1)
    rows = [first, _ws(2, depends_on=[first["id"]])]
    by_ws = {str(first["id"]): _cards("doing")}
    assert [s["status"] for s in rollup.workstreams(rows, by_ws)] == ["in_flight", "blocked"]


def test_a_dropped_dependency_no_longer_blocks():
    first = _ws(1, "dropped")
    rows = [first, _ws(2, depends_on=[first["id"]])]
    assert rollup.workstreams(rows, {})[1]["status"] == "next"


def test_progress_bar_segments_add_up_to_the_total():
    rows = [_ws(1)]
    step = rollup.workstreams(rows, {str(rows[0]["id"]): _cards("done", "next", "doing")})[0]
    assert step["progress"] == {"done": 1, "in_flight": 1, "needs_me": 0, "next": 1, "total": 3}


def test_project_sums_its_steps_and_names_the_current_one():
    rows = [_ws(1, "done"), _ws(2), _ws(3, "dropped")]
    by_ws = {str(rows[0]["id"]): _cards("done", "done"), str(rows[1]["id"]): _cards("doing")}
    out = _rolled(_project(), rollup.workstreams(rows, by_ws))
    assert out["progress"]["total"] == 3
    assert out["progress"]["done"] == 2
    assert (out["steps_done"], out["steps_total"]) == (1, 2)
    assert out["current"]["title"] == "Step 2"
    assert out["headline"] == "Step 2 is in flight. 1 of 2 workstreams done."


def test_a_paused_project_says_so_instead_of_its_next_step():
    out = _rolled(_project("paused"), rollup.workstreams([_ws(1)], {}))
    assert out["headline"] == "Paused."


def test_a_closed_step_fills_its_bar_even_with_no_cards():
    steps = rollup.workstreams([_ws(1, "done")], {})
    assert steps[0]["bar"] == {"done": 1.0, "in_flight": 0.0, "needs_me": 0.0, "next": 0.0}


def test_the_project_bar_weighs_each_step_equally_and_splits_steps_by_cards():
    rows = [_ws(1, "done"), _ws(2), _ws(3), _ws(4, "dropped")]
    by_ws = {str(rows[1]["id"]): _cards("done", "doing", "next", "next")}
    bar = _rolled(_project(), rollup.workstreams(rows, by_ws))["bar"]
    assert bar == {"done": 0.4167, "in_flight": 0.0833, "needs_me": 0.0, "next": 0.1667}


def test_a_project_parks_after_21_quiet_days():
    """PARK_AFTER is 21 days; changing it needs this test changed with it."""
    assert rollup.PARK_AFTER == timedelta(days=21)


def _quiet_for(delta, state="active"):
    row = _project(state) | {"created_at": NOW - delta}
    return _rolled(row, [], now=NOW)


def test_a_project_one_second_past_21_days_reads_parked():
    out = _quiet_for(rollup.PARK_AFTER + timedelta(seconds=1))
    assert out["tier"] == "parked"


def test_a_project_one_second_short_of_21_days_reads_active():
    out = _quiet_for(rollup.PARK_AFTER - timedelta(seconds=1))
    assert out["tier"] == "active"


@pytest.mark.parametrize("state", ["paused", "done", "dropped"])
def test_a_project_that_is_not_active_has_no_tier(state):
    assert _quiet_for(timedelta(days=90), state)["tier"] is None


def test_last_activity_is_the_newest_of_creation_plan_saves_and_card_moves():
    old = NOW - timedelta(days=100)
    row = _project() | {"created_at": old}
    only_created = _rolled(row, [], now=NOW)
    assert only_created["last_activity_at"] == old
    saved = _rolled(row, [], now=NOW, plan_saved_at=NOW - timedelta(days=30))
    assert saved["last_activity_at"] == NOW - timedelta(days=30)
    moved = _rolled(
        row,
        [],
        now=NOW,
        plan_saved_at=NOW - timedelta(days=30),
        card_moves=[NOW - timedelta(days=40), NOW - timedelta(days=2)],
    )
    assert moved["last_activity_at"] == NOW - timedelta(days=2)
    assert moved["tier"] == "active"


def test_a_card_move_unparks_a_parked_project():
    row = _project() | {"created_at": NOW - timedelta(days=60)}
    assert _rolled(row, [], now=NOW)["tier"] == "parked"
    assert _rolled(row, [], now=NOW, card_moves=[NOW - timedelta(days=1)])["tier"] == "active"


_COUNTED = {
    "events": ("e.at",),
    "decided": ("b.decided_at",),
    "jobs": ("j.created_at", "j.started_at", "j.finished_at"),
    "pr_merged": ("s.merged_at",),
    "sessions": ("a.last_heard_at",),
}


def test_each_counted_source_feeds_moved_at():
    """last_moves reads exactly the five counted sources, each from its timestamp columns."""
    assert set(board_store.MOVE_SOURCES) == set(_COUNTED)
    for name, columns in _COUNTED.items():
        assert all(c in board_store.MOVE_SOURCES[name] for c in columns), name
    assert all(arm in board_store.MOVES for arm in board_store.MOVE_SOURCES.values())


@pytest.mark.parametrize(
    "excluded",
    [
        "updated_at",
        "fetched_at",
        "attempted_at",
        "latest_update",
        "dispatch",
        "rank",
        "b.created_at",
    ],
)
def test_last_moves_ignores_what_noise_moves(excluded):
    """Rank shifts, title edits, PR refetches, latest_update writes and card creation stay out."""
    assert excluded not in board_store.MOVES


def test_a_session_on_main_or_master_never_moves_a_card():
    """The sessions arm matches a card's session_branch only past the unmatched-branch list."""
    arm = board_store.MOVE_SOURCES["sessions"]
    assert "a.card_id = b.id" in arm
    assert "a.branch = b.session_branch" in arm
    assert "<> ALL($2::text[])" in arm


async def test_last_moves_asks_once_and_keys_by_card():
    first, second = uuid.uuid4(), uuid.uuid4()
    pool = MagicMock()
    pool.fetch = AsyncMock(
        return_value=[{"item_id": first, "moved_at": NOW}, {"item_id": second, "moved_at": NOW}]
    )
    with patch.object(board_store, "get_pool", return_value=pool):
        found = await board_store.last_moves()
    assert found == {first: NOW, second: NOW}
    pool.fetch.assert_awaited_once()
    sql, off_board, unmatched = pool.fetch.call_args.args
    assert sql == board_store.MOVES
    assert off_board == list(board_store.OFF_BOARD)
    assert unmatched == ["main", "master"]


def _built(*, cards, moves, plan_saves, row=None, when=NOW):
    stream_id = uuid.uuid4()
    row = row or _project() | {"created_at": when - timedelta(days=90), "latest_update_at": when}
    streams = {row["id"]: [_ws(1) | {"id": stream_id, "project_id": row["id"]}]}
    cards = [c | {"workstream_id": str(stream_id)} for c in cards]
    return row, streams, cards, moves, plan_saves


async def _read(row, streams, cards, moves, plan_saves, when=NOW):
    with (
        patch.object(projects, "_workstreams", AsyncMock(return_value=streams)),
        patch.object(projects.service, "cards", AsyncMock(return_value=cards)),
        patch.object(projects.board_store, "last_moves", AsyncMock(return_value=moves)),
        patch.object(projects, "_plan_saves", AsyncMock(return_value=plan_saves)),
        patch.object(projects, "datetime", MagicMock(now=lambda tz: when)),
    ):
        return (await projects._build([row], with_cards=False))[0]


async def test_a_project_reads_its_home_cards_newest_move():
    card_id = uuid.uuid4()
    card = {"id": f"item:{card_id}", "stage": "doing", "updated_at": NOW}
    moves = {card_id: NOW - timedelta(days=3)}
    out = await _read(*_built(cards=[card], moves=moves, plan_saves={}))
    assert out["last_activity_at"] == NOW - timedelta(days=3)
    assert out["tier"] == "active"


async def test_a_plan_save_moves_the_project():
    row, streams, cards, moves, _ = _built(cards=[], moves={}, plan_saves={})
    out = await _read(row, streams, cards, moves, {row["id"]: NOW - timedelta(days=5)})
    assert out["last_activity_at"] == NOW - timedelta(days=5)


async def test_card_updated_at_pr_fetched_at_and_latest_update_do_not_unpark():
    """A rank shift or title edit moves updated_at, a PR refetch moves fetched_at, and a
    latest_update write moves latest_update_at; none reaches last_activity_at."""
    card_id = uuid.uuid4()
    card = {
        "id": f"item:{card_id}",
        "stage": "next",
        "updated_at": NOW,
        "pr": {"fetched_at": NOW},
    }
    out = await _read(*_built(cards=[card], moves={}, plan_saves={}))
    assert out["last_activity_at"] == NOW - timedelta(days=90)
    assert out["tier"] == "parked"
    assert out["latest_update_at"] == NOW
