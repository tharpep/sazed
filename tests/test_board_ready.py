"""Card tier and the Next rule: which cards are ready to pick up, and what GET /board reports."""

import json
import uuid
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.board import projects, rollup, service, stages, views
from app.board import tools as board_tools
from app.routers import board as router

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
APPROVAL = {"at": NOW, "by": "pryce", "plan": "p1", "version": 1, "section": None}


def _ws(position, state="open", depends_on=()):
    return {
        "id": uuid.uuid4(),
        "title": f"Step {position}",
        "summary": "",
        "position": position,
        "state": state,
        "depends_on": list(depends_on),
    }


def _row(state="active", quiet_days=1):
    return {
        "id": uuid.uuid4(),
        "slug": "proj",
        "title": "Project",
        "summary": "",
        "state": state,
        "rank": 1,
        "repos": [],
        "plan": None,
        "latest_update": None,
        "latest_update_at": None,
        "updated_at": NOW,
        "created_at": NOW - timedelta(days=quiet_days),
    }


def _card(stage="next", ws=None, approval=None, **extra):
    return {
        "id": f"item:{uuid.uuid4()}",
        "stage": stage,
        "workstream_id": str(ws["id"]) if ws else None,
        "plan_approval": approval,
    } | extra


def _verdict(card, steps, state="active", quiet_days=1):
    """The card's tier and ready after the rollup reads it on the given steps."""
    by_ws = {s["id"]: [card] for s in steps if card["workstream_id"] == str(s["id"])}
    built = rollup.workstreams(steps, {str(k): v for k, v in by_ws.items()})
    project = rollup.project(_row(state, quiet_days), built, NOW, plan_saved_at=None, card_moves=[])
    return rollup.card_tier_and_ready(card, rollup.step_homes([project]))


def _first_blocks_second():
    first = _ws(1)
    return first, _ws(2, depends_on=[first["id"]])


def test_a_card_on_a_planned_step_is_not_ready():
    steps = [_ws(1), _ws(2)]
    assert _verdict(_card(ws=steps[1]), steps) == {"tier": "active", "ready": False}


def test_a_card_on_a_blocked_step_is_not_ready():
    first, second = _first_blocks_second()
    assert _verdict(_card(ws=second), [first, second])["ready"] is False


def test_a_card_on_the_next_step_is_ready():
    steps = [_ws(1), _ws(2)]
    assert _verdict(_card(ws=steps[0]), steps) == {"tier": "active", "ready": True}


def test_a_next_card_on_an_in_flight_step_is_ready():
    step = _ws(1)
    doing = _card("doing", ws=step)
    queued = _card(ws=step)
    built = rollup.workstreams([step], {str(step["id"]): [doing, queued]})
    assert built[0]["status"] == "in_flight"
    project = rollup.project(_row(), built, NOW, plan_saved_at=None, card_moves=[])
    assert rollup.card_tier_and_ready(queued, rollup.step_homes([project]))["ready"] is True


def test_a_next_card_on_a_needs_me_step_is_ready():
    step = _ws(1)
    waiting = _card("needs_me", ws=step)
    queued = _card(ws=step)
    built = rollup.workstreams([step], {str(step["id"]): [waiting, queued]})
    assert built[0]["status"] == "needs_me"
    project = rollup.project(_row(), built, NOW, plan_saved_at=None, card_moves=[])
    assert rollup.card_tier_and_ready(queued, rollup.step_homes([project]))["ready"] is True


def test_an_approved_card_on_a_planned_step_is_ready():
    steps = [_ws(1), _ws(2)]
    card = _card(ws=steps[1], approval=APPROVAL | {"changed_since": False})
    assert _verdict(card, steps)["ready"] is True


def test_an_approved_card_whose_plan_changed_on_a_planned_step_is_ready():
    steps = [_ws(1), _ws(2)]
    card = _card(ws=steps[1], approval=APPROVAL | {"changed_since": True})
    assert _verdict(card, steps)["ready"] is True


def test_an_approved_card_on_a_blocked_step_is_not_ready():
    first, second = _first_blocks_second()
    card = _card(ws=second, approval=APPROVAL | {"changed_since": False})
    assert _verdict(card, [first, second])["ready"] is False


@pytest.mark.parametrize("state", ["done", "dropped"])
def test_an_approved_card_on_a_closed_step_is_not_ready(state):
    steps = [_ws(1, state)]
    assert _verdict(_card(ws=steps[0], approval=APPROVAL), steps)["ready"] is False


def test_a_ranked_loose_card_is_ready_and_has_no_tier():
    assert _verdict(_card(rank=3), []) == {"tier": None, "ready": True}


def test_a_card_in_a_parked_project_is_not_ready():
    steps = [_ws(1)]
    got = _verdict(_card(ws=steps[0], approval=APPROVAL), steps, quiet_days=60)
    assert got == {"tier": "parked", "ready": False}


@pytest.mark.parametrize("state", ["paused", "done", "dropped"])
def test_a_card_in_a_paused_done_or_dropped_project_reads_parked_and_not_ready(state):
    steps = [_ws(1)]
    got = _verdict(_card(ws=steps[0]), steps, state=state)
    assert got == {"tier": "parked", "ready": False}


@pytest.mark.parametrize("stage", ["inbox", "doing", "needs_me", "done"])
def test_only_next_cards_are_ready(stage):
    steps = [_ws(1)]
    assert _verdict(_card(stage, ws=steps[0]), steps)["ready"] is False


def _read(cards):
    return patch.object(
        projects.service, "read", AsyncMock(return_value=SimpleNamespace(cards=cards))
    )


def _board(cards, moves, rows, streams):
    return (
        _read(cards),
        patch.object(projects.board_store, "last_moves", AsyncMock(return_value=moves)),
        patch.object(projects, "_rows", AsyncMock(return_value=rows)),
        patch.object(projects, "_workstreams", AsyncMock(return_value=streams)),
        patch.object(projects, "_plan_saves", AsyncMock(return_value={})),
        patch.object(projects, "datetime", MagicMock(now=lambda tz: NOW)),
    )


async def _run_board(cards, moves, rows, streams):
    patches = _board(cards, moves, rows, streams)
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        return await projects.board()


def _full_card(stage, ws=None, **extra):
    card_id = uuid.uuid4()
    return _card(stage, ws=ws, **extra) | {"id": f"item:{card_id}", "done_at": NOW}, card_id


async def test_board_carries_moved_at_tier_ready_and_next_ready():
    live, parked = _row(), _row(quiet_days=60) | {"slug": "old"}
    live_step = _ws(1) | {"project_id": live["id"]}
    old_step = _ws(1) | {"project_id": parked["id"]}
    queued, queued_id = _full_card("next", live_step)
    stale, _ = _full_card("next", old_step)
    loose, _ = _full_card("next")
    job = {"id": f"job:{uuid.uuid4()}", "stage": "needs_me", "workstream_id": None}
    job |= {"plan_approval": None, "done_at": None}
    moved = NOW - timedelta(days=2)
    out = await _run_board(
        [queued, stale, loose, job],
        {queued_id: moved},
        [live, parked],
        {live["id"]: [live_step], parked["id"]: [old_step]},
    )
    by_id = {c["id"]: c for c in out["cards"]}
    assert (by_id[queued["id"]]["tier"], by_id[queued["id"]]["ready"]) == ("active", True)
    assert by_id[queued["id"]]["moved_at"] == moved
    assert (by_id[stale["id"]]["tier"], by_id[stale["id"]]["ready"]) == ("parked", False)
    assert (by_id[loose["id"]]["tier"], by_id[loose["id"]]["ready"]) == (None, True)
    assert by_id[loose["id"]]["moved_at"] is None
    assert (by_id[job["id"]]["tier"], by_id[job["id"]]["ready"]) == (None, False)
    assert out["next_ready"] == 2


async def test_doing_and_needs_me_cards_in_a_parked_project_keep_their_stage():
    parked = _row(quiet_days=60)
    step = _ws(1) | {"project_id": parked["id"]}
    doing, _ = _full_card("doing", step)
    waiting, _ = _full_card("needs_me", step)
    out = await _run_board([doing, waiting], {}, [parked], {parked["id"]: [step]})
    assert [(c["stage"], c["tier"], c["ready"]) for c in out["cards"]] == [
        ("doing", "parked", False),
        ("needs_me", "parked", False),
    ]


async def test_board_stage_counts_ignore_tier_and_readiness():
    """counts is the stage tally of every card, ready or not, as before tier existed."""
    parked = _row(quiet_days=60)
    step = _ws(1) | {"project_id": parked["id"]}
    cards = [
        _full_card("next", step)[0],
        _full_card("next", step)[0],
        _full_card("next")[0],
        _full_card("doing", step)[0],
        _full_card("inbox")[0],
    ]
    expected = {s: sum(c["stage"] == s for c in cards) for s in stages.STAGES}
    out = await _run_board(cards, {}, [parked], {parked["id"]: [step]})
    assert out["counts"] == expected
    assert expected == {"inbox": 1, "next": 3, "doing": 1, "needs_me": 0, "done": 0}
    assert out["next_ready"] == 1
    assert len(out["cards"]) == 5


async def test_board_keeps_the_done_window_of_the_plain_board():
    old, _ = _full_card("done")
    old["done_at"] = NOW - timedelta(days=30)
    recent, _ = _full_card("done")
    recent["done_at"] = datetime.now(UTC)
    out = await _run_board([old, recent], {}, [], {})
    assert [c["id"] for c in out["cards"]] == [recent["id"]]


async def test_board_asks_for_the_moves_once():
    patches = _board([], {}, [], {})
    with ExitStack() as stack:
        mocks = [stack.enter_context(p) for p in patches]
        await projects.board()
    moves = mocks[1]
    moves.assert_awaited_once()


def _list_board():
    ready = {"id": "a", "stage": "next", "ready": True, "tier": None}
    waiting = {"id": "b", "stage": "next", "ready": False, "tier": "parked"}
    other = {"id": "c", "stage": "doing", "ready": False, "tier": "active"}
    return {"counts": {"next": 2, "doing": 1}, "cards": [ready, waiting, other]}


def test_board_list_for_next_shows_ready_cards_and_counts_the_rest():
    out = views.list_view(_list_board(), "next")
    assert [c["id"] for c in out["cards"]] == ["a"]
    assert out["not_ready"] == 1
    assert out["counts"] == {"next": 2, "doing": 1}


def test_board_list_for_another_stage_shows_every_card():
    out = views.list_view(_list_board(), "doing")
    assert [c["id"] for c in out["cards"]] == ["c"]
    assert "not_ready" not in out


def test_board_list_rows_carry_tier_and_ready():
    out = views.list_view(_list_board(), None)
    assert [(c["tier"], c["ready"]) for c in out["cards"]] == [
        (None, True),
        ("parked", False),
        ("active", False),
    ]


async def test_the_board_list_tool_reads_through_projects(monkeypatch):
    board = service.board([{"id": "a", "stage": "next", "ready": True}]) | {"next_ready": 1}
    monkeypatch.setattr(board_tools.projects, "board", AsyncMock(return_value=board))
    out = json.loads(await board_tools.handle("board_list", {"stage": "next"}))
    assert [c["id"] for c in out["cards"]] == ["a"]
    assert out["not_ready"] == 0


def test_a_large_next_column_stays_under_the_result_bound():
    cards = [
        {"id": f"item:{i}", "stage": "next", "ready": i % 2 == 0, "title": "t" * 2000}
        for i in range(400)
    ]
    out = views.list_view(views.jsonable(service.board(cards)), "next")
    assert views.result_chars(out) <= views.RESULT_CHARS
    assert len(out["cards"]) + out["cards_omitted"] == 200
    assert out["not_ready"] == 200


def test_get_board_returns_the_projects_board_shape():
    app = FastAPI()
    app.include_router(router.router, prefix="/board")
    card = {"id": "item:a", "stage": "next", "tier": "active", "ready": True, "moved_at": None}
    shape = service.board([card]) | {"next_ready": 1}
    with patch.object(projects, "board", AsyncMock(return_value=shape)):
        body = TestClient(app).get("/board").json()
    assert body["next_ready"] == 1
    assert body["counts"]["next"] == 1
    assert (body["cards"][0]["tier"], body["cards"][0]["ready"]) == ("active", True)
