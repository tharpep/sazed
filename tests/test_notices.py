import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app import notices
from app.automations import runner
from app.config import settings
from app.jobs import service

JOB = uuid.UUID(int=7)
CARD = uuid.UUID(int=8)
AUTO = uuid.UUID(int=9)


@pytest.fixture
def posted(monkeypatch):
    """Every POST to the gateway's /notify, captured; nothing reaches Pushover."""
    calls: list[dict] = []

    class FakeClient:
        async def post(self, url, json=None, headers=None, timeout=None):
            assert url == f"{settings.gateway_url}/notify"
            calls.append(json)
            return httpx.Response(200, json={"status": 1, "request": "r"})

    monkeypatch.setattr(notices, "get_client", lambda: FakeClient())
    return calls


@pytest.fixture
def card(monkeypatch):
    async def card_for_job(job_id):
        return CARD

    monkeypatch.setattr(service.store, "card_for_job", card_for_job)


async def test_a_notice_names_its_kind_and_ids_and_no_rule(posted):
    """Priority, expiry and link are the gateway's rule; Sazed never sends them."""
    assert await notices.notify_simple("job_done", "T", "B", {"job": "j"})
    assert posted == [{"kind": "job_done", "title": "T", "message": "B", "refs": {"job": "j"}}]


def _job(status, **meta):
    return {
        "id": JOB,
        "kind": "code_task",
        "status": status,
        "title": "Fix it",
        "meta": meta,
        "params": {"repo": "tharpep/sazed"},
        "result": "Done. It works.",
        "error": "boom",
    }


@pytest.mark.parametrize(
    ("job", "kind"),
    [
        (_job("needs_input", question="Which repo?"), "question"),
        (_job("paused", pause_reason="timeout"), "run_failed"),
        (_job("paused", pause_reason="rate_limit"), "routine"),
        (_job("succeeded", pr_url="u", pr_number=3, pr_draft=True), "run_failed"),
        (_job("succeeded", pr_url="u", pr_number=3), "job_done"),
        (_job("succeeded"), "job_done"),
        (_job("failed"), "run_failed"),
        (_job("timed_out"), "run_failed"),
    ],
)
async def test_each_job_outcome_sends_its_kind_with_job_and_card(posted, card, job, kind):
    await service._notify(job)
    (sent,) = posted
    assert sent["kind"] == kind
    assert sent["refs"] == {"job": str(JOB), "card": str(CARD)}


async def test_a_job_without_a_card_still_links_to_the_job(posted, monkeypatch):
    async def broken(job_id):
        raise RuntimeError("no pool")

    monkeypatch.setattr(service.store, "card_for_job", broken)
    await service._notify(_job("succeeded"))
    assert posted[0]["refs"] == {"job": str(JOB)}


async def test_green_ci_is_a_merge_call_on_the_card(posted, card, monkeypatch):
    from app.jobs import ci_watch

    async def pr(repo, n):
        return {"state": "open"}

    async def ci(repo, sha):
        return {"state": "success", "runs": []}

    async def settle(job, meta):
        return None

    monkeypatch.setattr(ci_watch, "pull_request", pr)
    monkeypatch.setattr(ci_watch, "_ci", ci)
    monkeypatch.setattr(ci_watch, "_settle", settle)
    await ci_watch._check(_job("succeeded", pr_number=3, pr_url="u", head_sha="abc"))
    (sent,) = posted
    assert sent["kind"] == "merge_call"
    assert sent["refs"] == {"job": str(JOB), "card": str(CARD)}


def _automation(outputs):
    return {
        "id": AUTO,
        "name": "Morning brief",
        "outputs": outputs,
        "action": {"type": "gateway_call", "method": "GET", "path": "/x"},
    }


@pytest.fixture
def run_env(monkeypatch):
    finished: list[str] = []

    async def finish_run(run_id, status, **kw):
        finished.append(status)

    async def call(action):
        return "success", "All quiet."

    monkeypatch.setattr(runner.store, "finish_run", finish_run)
    monkeypatch.setattr(runner, "_run_gateway_call", call)
    monkeypatch.setattr(settings, "automation_alerts", True)
    return finished


async def test_automation_output_is_routine_and_opens_the_automation(posted, run_env):
    await runner._execute(_automation({"pushover": {"title": "Brief"}}), uuid.uuid4())
    (sent,) = posted
    assert (sent["kind"], sent["title"]) == ("routine", "Brief")
    assert sent["refs"] == {"automation": str(AUTO)}


async def test_a_run_parked_on_approval_asks_permission(posted, run_env, monkeypatch):
    async def call(action):
        return "needs_approval", "Waiting."

    monkeypatch.setattr(runner, "_run_gateway_call", call)
    await runner._execute(_automation({}), uuid.uuid4())
    (sent,) = posted
    assert sent["kind"] == "permission" and sent["refs"] == {"automation": str(AUTO)}


async def test_a_failed_run_says_so_once(posted, run_env, monkeypatch):
    async def call(action):
        raise RuntimeError("gateway down")

    monkeypatch.setattr(runner, "_run_gateway_call", call)
    await runner._execute(_automation({"pushover": {}}), uuid.uuid4())
    (sent,) = posted
    assert sent["kind"] == "run_failed" and sent["refs"] == {"automation": str(AUTO)}


async def test_no_second_message_when_recording_fails_after_delivery(posted, monkeypatch):
    """The output already reached the phone; a DB error after it is not a second event."""
    calls = 0

    async def finish_run(run_id, status, **kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("db gone")

    async def call(action):
        return "success", "All quiet."

    monkeypatch.setattr(runner.store, "finish_run", finish_run)
    monkeypatch.setattr(runner, "_run_gateway_call", call)
    monkeypatch.setattr(settings, "automation_alerts", True)
    await runner._execute(_automation({"pushover": {"title": "Brief"}}), uuid.uuid4())
    assert [p["kind"] for p in posted] == ["routine"]


@pytest.fixture
def no_wait(monkeypatch):
    monkeypatch.setattr(notices, "RETRY_DELAYS", (0, 0))


def _gateway(monkeypatch, *responses):
    """The gateway answers each /notify POST with the next item: a status code or an error."""
    queue = list(responses)
    calls: list[dict] = []

    class FakeClient:
        async def post(self, url, json=None, headers=None, timeout=None):
            calls.append(json)
            answer = queue.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return httpx.Response(answer, json={})

    monkeypatch.setattr(notices, "get_client", lambda: FakeClient())
    return calls


async def test_a_plain_notice_makes_one_attempt(monkeypatch, no_wait):
    """Worker requests await job notices, so the default path never waits on a retry."""
    calls = _gateway(monkeypatch, httpx.ConnectError("down"))
    assert not await notices.notify_simple("job_done", "T", "B")
    assert len(calls) == 1


@pytest.mark.parametrize(
    "first", [httpx.ConnectError("down"), httpx.ConnectTimeout("slow"), 503, 429]
)
async def test_a_transient_failure_is_retried_until_delivered(monkeypatch, no_wait, first):
    calls = _gateway(monkeypatch, first, 200)
    assert await notices.notify_simple("run_failed", "T", "B", retry=True)
    assert len(calls) == 2


@pytest.mark.parametrize(
    "answer", [httpx.ReadTimeout("late"), httpx.RemoteProtocolError("cut"), 401]
)
async def test_a_maybe_delivered_or_refused_notice_is_not_retried(monkeypatch, no_wait, answer):
    """A read timeout may follow a sent Pushover; a retry would page twice."""
    calls = _gateway(monkeypatch, answer, 200)
    assert not await notices.notify_simple("run_failed", "T", "B", retry=True)
    assert len(calls) == 1


async def test_retries_are_bounded(monkeypatch, no_wait):
    calls = _gateway(monkeypatch, 503, 503, 503, 503)
    assert not await notices.notify_simple("run_failed", "T", "B", retry=True)
    assert len(calls) == 3


async def test_a_lost_failure_alert_is_recorded_on_the_run(monkeypatch, no_wait):
    _gateway(monkeypatch, 503, 503, 503)
    errors: list[str] = []

    async def finish_run(run_id, status, error=None, **kw):
        errors.append(error)

    async def call(action):
        raise RuntimeError("gateway down")

    monkeypatch.setattr(runner.store, "finish_run", finish_run)
    monkeypatch.setattr(runner, "_run_gateway_call", call)
    monkeypatch.setattr(settings, "automation_alerts", True)
    await runner._execute(_automation({}), uuid.uuid4())
    assert errors == [f"RuntimeError: gateway down [{runner.ALERT_LOST}]"]


async def test_the_failure_alert_is_sent_even_when_recording_the_run_fails(posted, monkeypatch):
    async def finish_run(run_id, status, **kw):
        raise RuntimeError("db gone")

    async def call(action):
        raise RuntimeError("gateway down")

    monkeypatch.setattr(runner.store, "finish_run", finish_run)
    monkeypatch.setattr(runner, "_run_gateway_call", call)
    monkeypatch.setattr(settings, "automation_alerts", True)
    await runner._execute(_automation({}), uuid.uuid4())
    (sent,) = posted
    assert sent["kind"] == "run_failed" and sent["refs"] == {"automation": str(AUTO)}


async def test_a_failed_run_is_recorded_on_a_second_try(posted, monkeypatch):
    """A run left 'running' would page again as interrupted at the next restart."""
    statuses: list[str] = []

    async def finish_run(run_id, status, **kw):
        statuses.append(status)
        if len(statuses) == 1:
            raise RuntimeError("db blip")

    async def call(action):
        raise RuntimeError("gateway down")

    monkeypatch.setattr(runner.store, "finish_run", finish_run)
    monkeypatch.setattr(runner, "_run_gateway_call", call)
    monkeypatch.setattr(settings, "automation_alerts", True)
    await runner._execute(_automation({}), uuid.uuid4())
    assert statuses == ["error", "error"]
    assert len(posted) == 1


async def _drain():
    while runner._run_tasks:
        await asyncio.gather(*list(runner._run_tasks))


@pytest.fixture
def missed(monkeypatch):
    """One slot claimed too late, then nothing due."""
    late = datetime.now(UTC) - runner.CATCH_UP - timedelta(minutes=1)
    claims = [[(_automation({}), late)], []]
    recorded: list[str] = []
    noted: list[str] = []

    async def claim_due(at):
        return claims.pop(0)

    async def record_missed(automation_id, error):
        recorded.append(error)
        return uuid.uuid4()

    async def set_error(run_id, error):
        noted.append(error)

    monkeypatch.setattr(runner.store, "claim_due", claim_due)
    monkeypatch.setattr(runner.store, "record_missed", record_missed)
    monkeypatch.setattr(runner.store, "set_error", set_error)
    monkeypatch.setattr(settings, "automation_alerts", True)
    return late, recorded, noted


async def test_a_missed_slot_alerts_once_per_run(posted, missed):
    late, recorded, noted = missed
    await runner._tick()
    await runner._tick()
    await _drain()
    (sent,) = posted
    assert sent["kind"] == "run_failed" and sent["title"] == "Automation missed: Morning brief"
    assert recorded == [f"was due {late.isoformat()}"] and noted == []


async def test_a_lost_missed_slot_alert_is_recorded_on_the_run(monkeypatch, missed, no_wait):
    late, recorded, noted = missed
    _gateway(monkeypatch, 503, 503, 503)
    await runner._tick()
    await _drain()
    assert noted == [f"was due {late.isoformat()} [{runner.ALERT_LOST}]"]


class _Pool:
    """Captures the SQL a store call sends."""

    def __init__(self):
        self.sql: list[str] = []

    async def fetchval(self, sql, *args):
        self.sql.append(sql)
        return uuid.uuid4()

    async def fetch(self, sql, *args):
        self.sql.append(sql)
        return []

    async def execute(self, sql, *args):
        self.sql.append(sql)


async def test_missed_and_stale_rows_are_closed_before_any_alert(monkeypatch):
    """Each alert follows a row already finished, so a restart can never alert the row again:
    a missed row is inserted with finished_at set, and only 'running' rows are marked stale."""
    from app.automations import store

    pool = _Pool()
    monkeypatch.setattr(store, "get_pool", lambda: pool)
    await store.record_missed(AUTO, "was due x")
    assert "'missed'" in pool.sql[0] and "finished_at" in pool.sql[0]
    await store.mark_stale_runs()
    assert "WHERE status = 'running'" in pool.sql[-1]
    assert "status = 'error'" in pool.sql[-1] and "finished_at = NOW()" in pool.sql[-1]


async def test_each_run_interrupted_by_a_restart_alerts_once(posted, monkeypatch):
    runs = [
        {"id": uuid.uuid4(), "automation_id": AUTO, "name": "Morning brief"},
        {"id": uuid.uuid4(), "automation_id": JOB, "name": "Scout"},
    ]
    stale = [runs, []]

    async def mark_stale_runs():
        return stale.pop(0)

    monkeypatch.setattr(runner.store, "mark_stale_runs", mark_stale_runs)
    monkeypatch.setattr(runner, "_loop", lambda: asyncio.sleep(0))
    monkeypatch.setattr(settings, "automations_scheduler", True)
    monkeypatch.setattr(settings, "database_url", "postgresql://test")
    monkeypatch.setattr(settings, "automation_alerts", True)
    await runner.start()
    await runner.start()
    await _drain()
    assert [p["title"] for p in posted] == [
        "Automation interrupted: Morning brief",
        "Automation interrupted: Scout",
    ]
    assert [p["refs"] for p in posted] == [{"automation": str(AUTO)}, {"automation": str(JOB)}]


async def test_a_lost_restart_alert_is_recorded_on_the_run(monkeypatch, no_wait):
    _gateway(monkeypatch, 503, 503, 503)
    run_id = uuid.uuid4()
    noted: list[tuple[uuid.UUID, str]] = []

    async def set_error(rid, error):
        noted.append((rid, error))

    monkeypatch.setattr(runner.store, "set_error", set_error)
    monkeypatch.setattr(settings, "automation_alerts", True)
    await runner._alert_stale([{"id": run_id, "automation_id": AUTO, "name": "Scout"}])
    assert noted == [(run_id, f"interrupted by restart [{runner.ALERT_LOST}]")]
