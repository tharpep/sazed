"""Activity's summary reports chat confirmations and held actions apart, so the console does not
count a held action twice. approvals_pending stays the total."""

from app.activity import service

NOW_COLUMNS = {
    "jobs_running": 11,
    "jobs_queued": 22,
    "jobs_waiting": 33,
    "runs_running": 44,
    "approvals_pending": 55,
    "confirmations_pending": 66,
    "held_pending": 77,
    "jobs_24h": 88,
}


class FakePool:
    """Returns no events and one counts row; keeps the SQL the counts query was given."""

    def __init__(self):
        self.fetchrow_sql: list[str] = []

    async def fetch(self, sql, *args):
        return []

    async def fetchrow(self, sql, *args):
        self.fetchrow_sql.append(sql)
        return dict(NOW_COLUMNS)


async def test_now_carries_the_total_and_both_parts(monkeypatch):
    pool = FakePool()
    monkeypatch.setattr(service, "get_pool", lambda: pool)

    now = (await service.summary())["now"]

    assert now["approvals_pending"] == 55
    assert now["confirmations_pending"] == 66
    assert now["held_pending"] == 77
    assert "jobs_24h" not in now


async def test_held_actions_are_counted_by_kind(monkeypatch):
    pool = FakePool()
    monkeypatch.setattr(service, "get_pool", lambda: pool)

    await service.summary()

    (sql,) = pool.fetchrow_sql
    assert "kind = 'held_action'" in " ".join(sql.split())
