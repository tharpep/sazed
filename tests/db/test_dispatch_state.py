"""dispatch_state and the run_rows view (migration 035) executed on Postgres."""

import json
from datetime import UTC, datetime
from typing import get_args

import pytest

from app.board import dispatch
from app.routers.dispatch import RowState

PLAN = "plan-a"
TASK = "task-1"

MAPPING = {
    "running": "running",
    "waiting": "needs_input",
    "done": "succeeded",
    "landed": "succeeded",
    "conflict": "failed",
    "failed": "failed",
    "blocked": "skipped",
    "timed_out": "timed_out",
}

NO_HEARTBEAT = [{"reason": "no_heartbeat"}, {"stop_reason": "no_heartbeat"}]


async def _state(pool, raw, meta=None, before=None, before_meta=None) -> str | None:
    return await pool.fetchval(
        "SELECT dispatch_state($1::text, $2::jsonb, $3::text, $4::jsonb)",
        raw,
        json.dumps(meta or {}),
        before,
        None if before_meta is None else json.dumps(before_meta),
    )


async def _view_state(pool, rows: list[tuple[float, str, dict]]) -> str:
    """Post the rows through the app's insert_row, then read the task's state from run_rows."""
    for ts, state, meta in rows:
        await dispatch.insert_row(PLAN, TASK, ts, state, "", None, None, None, meta)
    return await pool.fetchval("SELECT state FROM run_rows WHERE id = $1", f"{PLAN}:{TASK}")


def test_the_mapping_names_every_raw_word_but_cleaned():
    assert set(MAPPING) == set(get_args(RowState)) - {"cleaned"}


@pytest.mark.parametrize("raw", sorted(MAPPING))
async def test_each_raw_word_maps_to_its_run_state(pool, raw):
    assert await _state(pool, raw) == MAPPING[raw]


@pytest.mark.parametrize("raw", sorted(MAPPING))
async def test_run_rows_applies_the_same_mapping(pool, raw):
    assert await _view_state(pool, [(1.0, raw, {})]) == MAPPING[raw]


@pytest.mark.parametrize("meta", NO_HEARTBEAT)
async def test_a_failed_row_with_a_no_heartbeat_reason_is_timed_out(pool, meta):
    assert await _state(pool, "failed", meta) == "timed_out"


@pytest.mark.parametrize("meta", [{}, {"reason": "timeout"}, {"stop_reason": "budget"}])
async def test_a_failed_row_with_any_other_reason_stays_failed(pool, meta):
    assert await _state(pool, "failed", meta) == "failed"


@pytest.mark.parametrize("before", [None, "running", "waiting"])
async def test_cleaning_a_task_that_never_settled_cancels_it(pool, before):
    assert await _state(pool, "cleaned", before=before) == "cancelled"


@pytest.mark.parametrize("before", sorted(set(MAPPING) - {"running", "waiting"}))
async def test_a_cleaned_row_takes_the_state_of_the_row_before_it(pool, before):
    assert await _state(pool, "cleaned", before=before) == MAPPING[before]


@pytest.mark.parametrize("meta", NO_HEARTBEAT)
async def test_a_cleaned_row_reads_the_reason_of_the_row_before_it(pool, meta):
    assert await _state(pool, "cleaned", {}, "failed", meta) == "timed_out"
    assert await _state(pool, "cleaned", meta, "failed", {}) == "failed"


async def test_run_rows_cleans_with_the_latest_row_that_is_not_cleaned(pool):
    rows = [(1.0, "running", {}), (2.0, "done", {}), (3.0, "cleaned", {}), (4.0, "cleaned", {})]
    assert await _view_state(pool, rows) == "succeeded"


async def test_run_rows_cancels_a_task_cleaned_while_running(pool):
    assert await _view_state(pool, [(1.0, "running", {}), (2.0, "cleaned", {})]) == "cancelled"


async def test_run_rows_cancels_a_task_cleaned_before_it_ever_ran(pool):
    assert await _view_state(pool, [(1.0, "cleaned", {})]) == "cancelled"


async def test_rows_for_gives_each_row_its_own_run_state(pool):
    for ts, state in [(1.0, "running"), (2.0, "failed"), (3.0, "cleaned")]:
        await dispatch.insert_row(PLAN, TASK, ts, state, "", None, None, None, {})
    rows = await dispatch.rows_for(PLAN)
    assert [(r["state"], r["run_state"]) for r in rows] == [
        ("running", "running"),
        ("failed", "failed"),
        ("cleaned", "failed"),
    ]


async def test_rows_for_with_a_cutoff_keeps_later_rows_and_their_earlier_run_state(pool):
    for ts, state in [(1.0, "running"), (2.0, "failed"), (3.0, "cleaned")]:
        await dispatch.insert_row(PLAN, TASK, ts, state, "", None, None, None, {})
    rows = await dispatch.rows_for(PLAN, since=datetime.fromtimestamp(2.5, UTC))
    assert [(r["state"], r["run_state"]) for r in rows] == [("cleaned", "failed")]
