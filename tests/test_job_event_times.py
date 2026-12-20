"""`jobs.store.event_times_since`: one query for the event times of many jobs."""

import uuid
from datetime import UTC, datetime

from app.jobs import store

JOB_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
JOB_B = uuid.UUID("22222222-2222-2222-2222-222222222222")
SINCE = datetime(2026, 12, 19, 11, 55, tzinfo=UTC)


class _Pool:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.calls = []

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        return self.rows


async def test_event_times_since_makes_one_query_for_every_job_given(monkeypatch):
    pool = _Pool([(JOB_A, SINCE), (JOB_B, SINCE), (JOB_B, SINCE)])
    monkeypatch.setattr(store, "get_pool", lambda: pool)

    rows = await store.event_times_since([JOB_A, JOB_B], SINCE)

    [(sql, args)] = pool.calls
    assert args == ([JOB_A, JOB_B], SINCE)
    assert len(rows) == 3
    assert "job_events" in sql


async def test_event_times_since_reads_job_id_and_at_from_job_events_in_the_window(monkeypatch):
    pool = _Pool()
    monkeypatch.setattr(store, "get_pool", lambda: pool)

    await store.event_times_since([JOB_A], SINCE)

    [(sql, _)] = pool.calls
    assert "FROM job_events" in sql
    assert "job_id = ANY($1)" in sql
    assert "at >= $2" in sql
