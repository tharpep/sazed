"""dispatch.reap_silent (the reaper's SQL) executed on Postgres, and how its failed row sorts
against rows the worker posts later."""

import time
from datetime import UTC, datetime, timedelta

import pytest

from app.board import dispatch

PLAN = "plan-r"
TASK = "task-1"
GRACE_S = 60


async def _run_row(pool, ts: float, silent_for: timedelta) -> None:
    """A running row that arrived silent_for ago."""
    await dispatch.insert_row(PLAN, TASK, ts, "running", "", None, None, None, {})
    await pool.execute(
        "UPDATE dispatch_rows SET received_at = $1 WHERE plan = $2 AND task = $3",
        datetime.now(UTC) - silent_for,
        PLAN,
        TASK,
    )


async def _beat(pool, ago: timedelta) -> datetime:
    await dispatch.heartbeat(PLAN, TASK)
    beat_at = datetime.now(UTC) - ago
    await pool.execute(
        "UPDATE dispatch_heartbeats SET beat_at = $1 WHERE plan = $2 AND task = $3",
        beat_at,
        PLAN,
        TASK,
    )
    return beat_at


async def _run_state(pool) -> dict:
    return dict(
        await pool.fetchrow(
            "SELECT state, failure_class FROM run_rows WHERE id = $1", f"{PLAN}:{TASK}"
        )
    )


async def test_a_silent_running_task_gets_a_failed_row_that_reads_as_timed_out(pool):
    started = time.time() - 3600
    await _run_row(pool, started, timedelta(hours=1))

    reaped = await dispatch.reap_silent(GRACE_S)

    assert len(reaped) == 1
    row = reaped[0]
    assert (row["plan"], row["task"], row["state"]) == (PLAN, TASK, "failed")
    assert row["line"].startswith("no heartbeat since ")
    assert row["meta"]["stop_reason"] == "no_heartbeat"
    assert await _run_state(pool) == {"state": "timed_out", "failure_class": "worker_lost"}


async def test_a_task_that_never_beat_is_reaped_one_millisecond_after_its_running_row(pool):
    started = time.time() - 3600
    await _run_row(pool, started, timedelta(hours=1))
    await dispatch.reap_silent(GRACE_S)

    ts = await pool.fetchval("SELECT ts FROM dispatch_rows WHERE state = 'failed'")
    assert ts == pytest.approx(started + 0.001, abs=1e-6)


async def test_a_task_that_beat_is_reaped_at_its_last_beat(pool):
    await _run_row(pool, time.time() - 7200, timedelta(hours=2))
    beat_at = await _beat(pool, timedelta(minutes=30))
    await dispatch.reap_silent(GRACE_S)

    ts = await pool.fetchval("SELECT ts FROM dispatch_rows WHERE state = 'failed'")
    assert ts == pytest.approx(beat_at.timestamp(), abs=1e-3)


async def test_a_task_is_reaped_once(pool):
    await _run_row(pool, time.time() - 3600, timedelta(hours=1))
    assert len(await dispatch.reap_silent(GRACE_S)) == 1
    assert await dispatch.reap_silent(GRACE_S) == []
    assert await pool.fetchval("SELECT count(*) FROM dispatch_rows WHERE state = 'failed'") == 1


async def test_a_task_with_a_recent_row_is_not_reaped(pool):
    await _run_row(pool, time.time(), timedelta(seconds=1))
    assert await dispatch.reap_silent(GRACE_S) == []


async def test_a_recent_heartbeat_keeps_a_task_alive(pool):
    await _run_row(pool, time.time() - 3600, timedelta(hours=1))
    await _beat(pool, timedelta(seconds=1))
    assert await dispatch.reap_silent(GRACE_S) == []


async def test_a_task_whose_latest_row_is_not_running_is_not_reaped(pool):
    await _run_row(pool, time.time() - 3600, timedelta(hours=1))
    await dispatch.insert_row(PLAN, TASK, time.time() - 3000, "done", "", None, None, None, {})
    await pool.execute("UPDATE dispatch_rows SET received_at = now() - interval '1 hour'")
    assert await dispatch.reap_silent(GRACE_S) == []


@pytest.mark.parametrize(
    "worker_clock_behind_s",
    [0, pytest.param(900, marks=pytest.mark.xfail(strict=True, reason="card 3be2f2c5"))],
)
async def test_a_real_done_row_outranks_the_reaped_row_whatever_the_worker_clock(
    pool, worker_clock_behind_s
):
    """The worker finished after the reaper gave up on it; its done row decides the state even
    when the worker's clock runs behind Sazed's, which stamps the reaped row from its own beat."""
    now = time.time()
    await _run_row(pool, now - 3600 - worker_clock_behind_s, timedelta(hours=1))
    await _beat(pool, timedelta(minutes=10))
    assert len(await dispatch.reap_silent(GRACE_S)) == 1

    await dispatch.insert_row(
        PLAN, TASK, now - worker_clock_behind_s, "done", "", None, None, None, {}
    )

    assert (await _run_state(pool))["state"] == "succeeded"
