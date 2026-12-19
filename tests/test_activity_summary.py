"""Activity's summary reports chat confirmations and held actions apart from their total."""

from app.activity import service

NOW_COLUMNS = {
    "jobs_running": 11,
    "jobs_queued": 22,
    "jobs_waiting": 33,
    "runs_running": 44,
    "confirmations_pending": 2,
    "approvals_open": 5,
    "held_pending": 3,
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


async def test_total_is_confirmations_plus_open_approvals(monkeypatch):
    monkeypatch.setattr(service, "get_pool", lambda: FakePool())

    now = (await service.summary())["now"]

    assert now["approvals_pending"] == 7
    assert now["confirmations_pending"] == 2
    assert now["held_pending"] == 3
    assert "jobs_24h" not in now
    assert "approvals_open" not in now


async def test_held_count_reads_only_open_held_actions(monkeypatch):
    pool = FakePool()
    monkeypatch.setattr(service, "get_pool", lambda: pool)

    await service.summary()

    (sql,) = pool.fetchrow_sql
    flat = " ".join(sql.split())
    held = flat[flat.index("AS approvals_open") : flat.index("AS held_pending")]
    assert "kind = 'held_action'" in held
    assert "status = 'pending'" in held
    assert "expires_at > NOW()" in held


async def test_open_approvals_count_every_kind_until_expiry(monkeypatch):
    pool = FakePool()
    monkeypatch.setattr(service, "get_pool", lambda: pool)

    await service.summary()

    (sql,) = pool.fetchrow_sql
    flat = " ".join(sql.split())
    open_ = flat[flat.index("AS confirmations_pending") : flat.index("AS approvals_open")]
    assert "expires_at > NOW()" in open_
    assert "kind =" not in open_
