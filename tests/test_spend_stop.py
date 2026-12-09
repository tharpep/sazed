"""Card c41425f7, slice 6: over the monthly stop limit, think and model automations are skipped."""

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from app import spend_alert
from app.agent import think_loop, writer
from app.agents import runner as agent_runner
from app.agents.steps import Outcome
from app.automations import runner
from app.config import Settings, settings
from tests.test_choke_point import SpyPool
from tests.test_conversational_cards import FakePool
from tests.test_spend_alert import MTOK, NOW, _FakePool, _row

SKIP = "Skipped: the monthly spend stop is reached."
TITLE = "Spend stop: think and automations paused"
OVER = [_row("claude-sonnet-5-5", "chat", 2 * MTOK)]
UNDER = [_row("claude-sonnet-5-5", "chat", MTOK // 2)]
AUTO = uuid.UUID(int=9)


class QueryRaises(_FakePool):
    async def fetch(self, query, *args):
        raise AssertionError("the spend table was queried")


class QueryFails(_FakePool):
    async def fetch(self, query, *args):
        raise ConnectionError("db gone")


class RecordingPool(_FakePool):
    def __init__(self, rows):
        super().__init__(rows)
        self.windows: list[tuple] = []

    async def fetch(self, query, *args):
        self.windows.append(args)
        return self.rows


class _StopPool(_FakePool):
    gateway_down = False

    async def execute(self, query, month, pct):
        self.sent.discard((month, pct))


@pytest.fixture
def stop(monkeypatch):
    """A stop limit of $10, a spend pool, and the pushes it sends."""
    pool = _StopPool([])
    messages: list[tuple[str, str, str]] = []

    async def fake_notify(kind, title, body, refs=None, *, retry=False):
        messages.append((title, body, kind))
        return not pool.gateway_down

    monkeypatch.setattr(spend_alert, "get_pool", lambda: pool)
    monkeypatch.setattr(spend_alert, "notify_simple", fake_notify)
    monkeypatch.setattr(settings, "spend_stop_monthly_usd", "10")
    monkeypatch.setattr(settings, "spend_alert_monthly_usd", "")
    monkeypatch.setattr(settings, "spend_alert_steps_pct", [100])
    monkeypatch.setattr(settings, "spend_alert_timezone", "America/New_York")
    return pool, messages


def test_the_stop_setting_is_a_string_defaulting_to_empty():
    assert Settings.model_fields["spend_stop_monthly_usd"].default == ""


@pytest.mark.parametrize(
    ("raw", "expected"), [("", 0), ("0", 0), ("abc", 0), ("$40", 40), ("40.5", 40.5)]
)
def test_stop_limit_parses_like_the_alert_limit(monkeypatch, raw, expected):
    monkeypatch.setattr(settings, "spend_stop_monthly_usd", raw)
    assert spend_alert.stop_limit() == expected


async def test_over_stop_is_true_at_or_above_the_limit(stop):
    pool, _ = stop
    pool.rows = [_row("claude-sonnet-5-5", "chat", MTOK)]
    assert await spend_alert.over_stop(NOW) is True
    pool.rows = OVER
    assert await spend_alert.over_stop(NOW) is True


async def test_over_stop_is_false_under_the_limit(stop):
    pool, _ = stop
    pool.rows = UNDER
    assert await spend_alert.over_stop(NOW) is False


@pytest.mark.parametrize("raw", ["", "0", "abc"])
async def test_over_stop_sends_no_query_when_off(stop, monkeypatch, raw):
    monkeypatch.setattr(spend_alert, "get_pool", lambda: QueryRaises(OVER))
    monkeypatch.setattr(settings, "spend_stop_monthly_usd", raw)
    assert await spend_alert.over_stop(NOW) is False


async def test_over_stop_sums_the_calendar_month_in_the_alert_zone(stop, monkeypatch):
    pool = RecordingPool(UNDER)
    monkeypatch.setattr(spend_alert, "get_pool", lambda: pool)
    await spend_alert.over_stop(NOW)
    start, end, _ = spend_alert.month_bounds(NOW, spend_alert.timezone())
    assert pool.windows == [(start, end)]


async def test_over_stop_fails_closed_on_a_query_error(stop, monkeypatch, caplog):
    monkeypatch.setattr(spend_alert, "get_pool", lambda: QueryFails([]))
    assert await spend_alert.over_stop(NOW) is True
    assert "db gone" in caplog.text


async def test_announce_stop_sends_once_a_month(stop):
    pool, messages = stop
    pool.rows = OVER
    await spend_alert.announce_stop(NOW)
    await spend_alert.announce_stop(NOW)
    assert len(messages) == 1
    title, body, kind = messages[0]
    assert (title, kind) == (TITLE, "spend_warning")
    assert "$20.00" in body and "$10.00" in body
    assert "chat" in body.lower()


async def test_announce_stop_sends_again_next_month(stop):
    pool, messages = stop
    pool.rows = OVER
    await spend_alert.announce_stop(NOW)
    await spend_alert.announce_stop(datetime(2026, 11, 15, tzinfo=UTC))
    assert len(messages) == 2


async def test_the_stop_claim_cannot_collide_with_an_alert_step(stop, monkeypatch):
    pool, messages = stop
    pool.rows = OVER
    monkeypatch.setattr(settings, "spend_alert_monthly_usd", "10")
    assert spend_alert.STOP_CLAIM_PCT == 0
    assert await spend_alert.check_spend(NOW) is True
    await spend_alert.announce_stop(NOW)
    assert [m[0] == TITLE for m in messages] == [False, True]
    assert ("2026-10", 0) in pool.sent and ("2026-10", 100) in pool.sent


async def test_announce_stop_never_raises(stop, monkeypatch, caplog):
    pool, _ = stop
    pool.rows = OVER

    async def broken(kind, title, body, refs=None, *, retry=False):
        raise RuntimeError("gateway down")

    monkeypatch.setattr(spend_alert, "notify_simple", broken)
    await spend_alert.announce_stop(NOW)
    monkeypatch.setattr(spend_alert, "get_pool", lambda: QueryFails([]))
    await spend_alert.announce_stop(NOW)
    assert "gateway down" in caplog.text and "db gone" in caplog.text


# think


@pytest.fixture
def think(monkeypatch):
    """run_think with a spy pool, a scripted model and a recorded writer lease."""
    pool = SpyPool()
    saved: list[str] = []
    leases: list[object] = []
    model = AsyncMock()

    async def save(pool_, sid, role, content):
        saved.append(role)

    async def no_memory():
        return []

    real_hold = writer.hold

    def hold(lease, **kw):
        leases.append(lease)
        return real_hold(lease, **kw)

    class Client:
        messages = model

    monkeypatch.setattr(think_loop, "get_pool", lambda: pool)
    monkeypatch.setattr(think_loop, "load_memory", no_memory)
    monkeypatch.setattr(think_loop, "_save_message", save)
    monkeypatch.setattr(think_loop, "get_client", lambda: Client())
    monkeypatch.setattr(think_loop.writer, "hold", hold)
    monkeypatch.setattr(settings, "llm_cost_tracking", False)
    return pool, saved, leases, model


def _stub_stop(monkeypatch, over: bool) -> AsyncMock:
    announce = AsyncMock()
    monkeypatch.setattr(spend_alert, "over_stop", AsyncMock(return_value=over), raising=False)
    monkeypatch.setattr(spend_alert, "announce_stop", announce, raising=False)
    return announce


async def test_think_over_the_stop_skips_without_a_model_call(monkeypatch, think):
    pool, saved, leases, model = think
    announce = _stub_stop(monkeypatch, True)
    session_id, acted, summary = await think_loop.run_think(None, "morning", None, None)
    assert (acted, summary) == (False, SKIP)
    assert session_id == think_loop._THINK_SESSIONS["morning"]
    model.create.assert_not_called()
    assert pool.calls == [] and saved == [] and leases == []
    announce.assert_awaited_once_with()


async def test_think_under_the_stop_runs_and_announces_nothing(monkeypatch, think):
    pool, saved, leases, model = think
    announce = _stub_stop(monkeypatch, False)
    from tests.test_change_record import _END

    model.create.return_value = _END
    _, _, summary = await think_loop.run_think(None, "morning", None, None)
    model.create.assert_awaited_once()
    assert summary != SKIP and saved and len(leases) == 1
    announce.assert_not_awaited()


async def test_think_with_the_stop_off_sends_no_spend_query(monkeypatch, think):
    _, _, _, model = think
    from tests.test_change_record import _END

    monkeypatch.setattr(spend_alert, "get_pool", lambda: QueryRaises([]))
    monkeypatch.setattr(settings, "spend_stop_monthly_usd", "")
    model.create.return_value = _END
    await think_loop.run_think(None, "morning", None, None)
    model.create.assert_awaited_once()


async def test_think_over_the_real_limit_skips_and_pushes_once(monkeypatch, think, stop):
    pool, messages = stop
    pool.rows = OVER
    _, _, _, model = think
    monkeypatch.setattr(think_loop, "get_pool", lambda: FakePool())
    for _ in range(2):
        _, acted, summary = await think_loop.run_think(None, "morning", None, None)
        assert (acted, summary) == (False, SKIP)
    model.create.assert_not_called()
    assert [m[0] for m in messages] == [TITLE]


# automations


def _automation(action: dict) -> dict:
    return {
        "id": AUTO,
        "name": "Morning brief",
        "outputs": {"pushover": {"title": "Brief"}},
        "trigger": {},
        "action": action,
    }


PROMPT = {"type": "sazed_prompt", "prompt": "go"}
AGENT = {"type": "agent", "name": "t"}
JOB = {"type": "job", "kind": "research", "input": "x"}
GATEWAY = {"type": "gateway_call", "method": "GET", "path": "/x"}


@pytest.fixture
def run(monkeypatch):
    """What an automation run did: how it finished, which actions ran, and what it delivered."""

    class Seen:
        finished: list[tuple[str, dict]] = []
        ran: list[str] = []
        delivered: list[str] = []

    seen = Seen()
    seen.finished, seen.ran, seen.delivered = [], [], []

    async def finish_run(run_id, status, **kw):
        seen.finished.append((status, kw))

    async def run_prompt(automation):
        seen.ran.append("sazed_prompt")
        return "success", "ok", uuid.uuid4()

    async def run_job(action, run_id):
        seen.ran.append("job")
        return "success", "ok", None, {}

    async def run_gateway(action):
        seen.ran.append("gateway_call")
        return "success", "ok"

    async def agent_run(action, run_id):
        seen.ran.append("agent")
        return Outcome("success", "ok")

    async def agent_resume(approval):
        seen.ran.append("agent_resume")
        return Outcome("success", "ok")

    async def deliver(name, outputs, text, refs, **kw):
        seen.delivered.append(text)
        return ["pushover"]

    monkeypatch.setattr(runner.store, "finish_run", finish_run)
    monkeypatch.setattr(runner, "_run_prompt", run_prompt)
    monkeypatch.setattr(runner, "_run_job", run_job)
    monkeypatch.setattr(runner, "_run_gateway_call", run_gateway)
    monkeypatch.setattr(runner, "_deliver", deliver)
    monkeypatch.setattr(agent_runner, "run", agent_run)
    monkeypatch.setattr(agent_runner, "resume", agent_resume)
    return seen


@pytest.mark.parametrize("action", [PROMPT, AGENT], ids=["sazed_prompt", "agent"])
async def test_a_model_automation_over_the_stop_is_skipped(monkeypatch, run, action):
    announce = _stub_stop(monkeypatch, True)
    await runner._execute(_automation(action), uuid.uuid4())
    assert run.finished == [("skipped", {"output": SKIP})]
    assert run.ran == [] and run.delivered == []
    announce.assert_awaited_once_with()


@pytest.mark.parametrize("action", [JOB, GATEWAY], ids=["job", "gateway_call"])
async def test_a_job_or_gateway_automation_runs_over_the_stop(monkeypatch, run, action):
    announce = _stub_stop(monkeypatch, True)
    await runner._execute(_automation(action), uuid.uuid4())
    assert run.ran == [action["type"]]
    assert [status for status, _ in run.finished] == ["success"]
    spend_alert.over_stop.assert_not_awaited()
    announce.assert_not_awaited()


async def test_an_approved_agent_resume_runs_over_the_stop(monkeypatch, run):
    announce = _stub_stop(monkeypatch, True)
    await runner._execute(_automation(AGENT), uuid.uuid4(), resume={"payload": {}})
    assert run.ran == ["agent_resume"]
    assert [status for status, _ in run.finished] == ["success"]
    spend_alert.over_stop.assert_not_awaited()
    announce.assert_not_awaited()


@pytest.mark.parametrize("action", [PROMPT, AGENT], ids=["sazed_prompt", "agent"])
async def test_a_model_automation_under_the_stop_runs(monkeypatch, run, action):
    announce = _stub_stop(monkeypatch, False)
    await runner._execute(_automation(action), uuid.uuid4())
    assert run.ran == [action["type"]]
    assert [status for status, _ in run.finished] == ["success"]
    announce.assert_not_awaited()


@pytest.mark.parametrize("action", [PROMPT, AGENT], ids=["sazed_prompt", "agent"])
async def test_a_model_automation_with_the_stop_off_sends_no_spend_query(monkeypatch, run, action):
    monkeypatch.setattr(spend_alert, "get_pool", lambda: QueryRaises(OVER))
    monkeypatch.setattr(settings, "spend_stop_monthly_usd", "")
    await runner._execute(_automation(action), uuid.uuid4())
    assert run.ran == [action["type"]]
    assert [status for status, _ in run.finished] == ["success"]


@pytest.mark.parametrize("action", [PROMPT, AGENT], ids=["sazed_prompt", "agent"])
async def test_a_model_automation_is_skipped_when_the_spend_query_fails(
    monkeypatch, run, stop, action
):
    monkeypatch.setattr(spend_alert, "get_pool", lambda: QueryFails([]))
    await runner._execute(_automation(action), uuid.uuid4())
    assert run.finished == [("skipped", {"output": SKIP})]
    assert run.ran == []


async def test_a_failed_announcement_is_sent_again_at_the_next_skip(stop):
    """A push the gateway did not take frees the month's claim, so the next skip announces."""
    pool, messages = stop
    pool.rows = OVER
    pool.gateway_down = True
    await spend_alert.announce_stop(NOW)
    pool.gateway_down = False
    await spend_alert.announce_stop(NOW)
    await spend_alert.announce_stop(NOW)
    assert [m[0] for m in messages] == [TITLE, TITLE]


@pytest.mark.parametrize("raw", ["nan", "inf", "-inf"])
async def test_a_limit_that_is_not_finite_is_off(stop, monkeypatch, raw):
    """A non-finite stop limit reads as off, never as a stop that cannot trip."""
    monkeypatch.setattr(settings, "spend_stop_monthly_usd", raw)
    assert spend_alert.stop_limit() == 0.0
