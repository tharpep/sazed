"""The spend stop on Postgres: the month window over llm_calls, and the claim row that dedups."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from app import spend_alert
from app.config import settings

MTOK = 1_000_000
TZ = ZoneInfo("America/New_York")
NOW = datetime(2026, 10, 15, 12, tzinfo=UTC)


@pytest.fixture
def stop(monkeypatch):
    monkeypatch.setattr(settings, "spend_stop_monthly_usd", "15")
    monkeypatch.setattr(settings, "spend_alert_timezone", "America/New_York")
    messages: list[str] = []

    async def fake_notify(kind, title, body, refs=None, *, retry=False):
        messages.append(title)
        return True

    monkeypatch.setattr(spend_alert, "notify_simple", fake_notify)
    return messages


async def _call(pool, at: datetime, out_tokens: int = MTOK) -> None:
    await pool.execute(
        "INSERT INTO llm_calls (timestamp, model, purpose, output_tokens)"
        " VALUES ($1, 'claude-sonnet-5-5', 'chat', $2)",
        at,
        out_tokens,
    )


async def test_over_stop_sums_only_the_month_window(pool, stop):
    await _call(pool, datetime(2026, 10, 1, tzinfo=TZ))
    await _call(pool, datetime(2026, 9, 30, 23, 59, tzinfo=TZ), 5 * MTOK)
    await _call(pool, datetime(2026, 11, 1, tzinfo=TZ), 5 * MTOK)
    assert await spend_alert.over_stop(NOW) is False
    await _call(pool, datetime(2026, 10, 20, tzinfo=TZ), MTOK // 2)
    assert await spend_alert.over_stop(NOW) is True


async def test_over_stop_is_false_with_no_calls(pool, stop):
    assert await spend_alert.over_stop(NOW) is False


async def test_announce_stop_claims_one_row_a_month(pool, stop):
    await _call(pool, datetime(2026, 10, 2, tzinfo=TZ), 2 * MTOK)
    await spend_alert.announce_stop(NOW)
    await spend_alert.announce_stop(NOW)
    assert len(stop) == 1
    rows = await pool.fetch("SELECT month, pct, spend_usd FROM spend_alerts")
    assert [(r["month"], r["pct"], r["spend_usd"]) for r in rows] == [("2026-10", 0, 20.0)]


async def test_announce_stop_sends_again_in_a_new_month(pool, stop):
    await _call(pool, datetime(2026, 10, 2, tzinfo=TZ), 2 * MTOK)
    await _call(pool, datetime(2026, 11, 2, tzinfo=TZ), 2 * MTOK)
    await spend_alert.announce_stop(NOW)
    await spend_alert.announce_stop(datetime(2026, 11, 15, tzinfo=UTC))
    assert len(stop) == 2
    months = await pool.fetch("SELECT month FROM spend_alerts ORDER BY month")
    assert [r["month"] for r in months] == ["2026-10", "2026-11"]


async def test_the_stop_claim_does_not_block_an_alert_step(pool, stop, monkeypatch):
    monkeypatch.setattr(settings, "spend_alert_monthly_usd", "10")
    monkeypatch.setattr(settings, "spend_alert_steps_pct", [100])
    await _call(pool, datetime(2026, 10, 2, tzinfo=TZ), 2 * MTOK)
    await spend_alert.announce_stop(NOW)
    assert await spend_alert.check_spend(NOW) is True
    pcts = await pool.fetch("SELECT pct FROM spend_alerts ORDER BY pct")
    assert [r["pct"] for r in pcts] == [0, 100]


async def test_a_failed_announcement_frees_its_claim_row(pool, stop, monkeypatch):
    """The gateway refusing the push deletes the month's stop row, so a later skip retries."""
    await _call(pool, datetime(2026, 10, 10, tzinfo=TZ), 2 * MTOK)

    async def refused(kind, title, body, refs=None, *, retry=False):
        return False

    monkeypatch.setattr(spend_alert, "notify_simple", refused)
    await spend_alert.announce_stop(NOW)
    assert await pool.fetchval("SELECT count(*) FROM spend_alerts WHERE pct = 0") == 0
