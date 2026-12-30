"""store.last_event_times on Postgres: when each job was last heard from, however long ago."""

import uuid
from datetime import UTC, datetime, timedelta

from app.jobs import store


async def _job(pool) -> uuid.UUID:
    job = await store.create_job(
        kind="research",
        agent="agy",
        model="m",
        profile="research",
        title="t",
        prompt="p",
        params={"question": "q"},
        requested_by="console",
    )
    return job["id"]


async def _event(pool, job: uuid.UUID, at: datetime) -> None:
    await pool.execute(
        "INSERT INTO job_events (job_id, at, event) VALUES ($1, $2, '{}'::jsonb)", job, at
    )


async def test_last_event_times_is_each_asked_jobs_newest_event_however_old(pool):
    busy, old, silent, unasked = [await _job(pool) for _ in range(4)]
    now = datetime.now(UTC)
    await _event(pool, busy, now - timedelta(days=2))
    await _event(pool, busy, now - timedelta(seconds=10))
    await _event(pool, old, now - timedelta(days=3))
    await _event(pool, old, now - timedelta(days=4))
    await _event(pool, unasked, now)

    rows = await store.last_event_times([busy, old, silent])

    assert len(rows) == 2
    assert {r["job_id"]: r["at"] for r in rows} == {
        busy: now - timedelta(seconds=10),
        old: now - timedelta(days=3),
    }


async def test_last_event_times_of_no_jobs_is_empty(pool):
    assert list(await store.last_event_times([])) == []
