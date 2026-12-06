"""Failed worker jobs reach the phone (card c19b14b6, slice 2, part A).

A job that ends failed or timed out alerts whoever started it, except automation runs (they alert
on their own) and bake-off arms (one ping when the last arm settles). One failure push per 15
minutes: a failure inside the window is logged instead, and only failure pushes count toward it.
"""

import logging
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.jobs import service, store

JOB_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
WINDOW_S = 15 * 60


def _job(**overrides):
    job = {
        "id": JOB_ID,
        "kind": "change",
        "agent": "claude",
        "model": "claude-sonnet-5-5",
        "profile": "change",
        "title": "Fix the flaky test",
        "status": "failed",
        "params": {},
        "meta": {},
        "result": None,
        "error": "worker exited with code 1",
        "requested_by": "mcp",
        "agent_session_id": None,
        "notify": False,
        "started_at": None,
        "created_at": None,
        "finished_at": None,
    }
    return job | overrides


class Pushes:
    """Records each notify_simple call; `sent` is what the gateway answers."""

    def __init__(self):
        self.calls = []
        self.sent = True

    async def __call__(self, kind, title, body, refs=None, **kwargs):
        self.calls.append({"kind": kind, "title": title, "body": body, "refs": refs})
        return self.sent

    def kinds(self):
        return [c["kind"] for c in self.calls]


class Clock:
    def __init__(self):
        self.now = 10_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def pushes(monkeypatch):
    pushes = Pushes()

    async def no_card(job_id):
        return None

    monkeypatch.setattr(service, "notify_simple", pushes)
    monkeypatch.setattr(service, "_save_to_kb", AsyncMock())
    monkeypatch.setattr(service.learning, "record", AsyncMock())
    monkeypatch.setattr(service, "_schedule_session_note", MagicMock())
    monkeypatch.setattr(service, "_notify_bakeoff_done", AsyncMock())
    monkeypatch.setattr(store, "card_for_job", no_card)
    return pushes


@pytest.fixture
def clock(monkeypatch):
    """The failure window runs on service._clock() (seconds, monotonic) and keeps the time of the
    last failure push in service._failure_push_at (None when there was none)."""
    clock = Clock()
    monkeypatch.setattr(service, "_clock", clock)
    monkeypatch.setattr(service, "_failure_push_at", None)
    return clock


@pytest.mark.parametrize("status", ["failed", "timed_out"])
@pytest.mark.parametrize(
    "requested_by", ["mcp", "console", "think", "session:22222222-2222-2222-2222-222222222222"]
)
def test_a_failed_job_notifies_whoever_started_it(status, requested_by):
    assert service.should_notify(_job(status=status, requested_by=requested_by)) is True


@pytest.mark.parametrize("status", ["failed", "timed_out"])
@pytest.mark.parametrize("requested_by", ["automation", "automation-run:abc"])
def test_a_failed_automation_job_does_not_notify_it_alerts_on_its_own(status, requested_by):
    assert service.should_notify(_job(status=status, requested_by=requested_by)) is False


@pytest.mark.parametrize(
    ("job", "expected"),
    [
        (_job(status="succeeded", requested_by="mcp"), False),
        (_job(status="succeeded", requested_by="session:abc"), False),
        (_job(status="cancelled", requested_by="mcp"), False),
        (_job(status="needs_input", requested_by="console"), True),
        (_job(status="needs_input", requested_by="session:abc"), False),
        (_job(status="paused", requested_by="mcp"), True),
        (_job(status="paused", requested_by="session:abc"), False),
        (_job(status="succeeded", requested_by="mcp", notify=True), True),
        (_job(status="needs_input", requested_by="automation-run:abc"), False),
    ],
)
def test_the_other_statuses_notify_as_they_did_before(job, expected):
    assert service.should_notify(job) is expected


@pytest.mark.parametrize("status", ["failed", "timed_out"])
async def test_finishing_a_failed_job_sends_one_run_failed_push(pushes, clock, status):
    await service.on_finished(
        _job(status=status, error="boom", requested_by="session:22222222-2222-2222-2222-22222222")
    )
    (call,) = pushes.calls
    assert call["kind"] == "run_failed"
    assert call["refs"]["job"] == str(JOB_ID)
    assert "boom" in call["body"]


async def test_a_failed_automation_job_sends_no_push(pushes, clock):
    await service.on_finished(_job(requested_by="automation-run:abc"))
    assert pushes.calls == []


async def test_a_failed_bake_off_arm_sends_no_failure_push_only_the_bake_off_ping(
    pushes, clock, monkeypatch
):
    pinged = AsyncMock()
    monkeypatch.setattr(service, "_notify_bakeoff_done", pinged)
    await service.on_finished(_job(requested_by=f"{store.BAKEOFF_PREFIX}abc12345"))
    assert pushes.calls == []
    pinged.assert_awaited_once_with("abc12345")
    assert service._failure_push_at is None


async def test_a_job_that_succeeded_for_mcp_still_sends_nothing(pushes, clock):
    await service.on_finished(_job(status="succeeded", result="done", requested_by="mcp"))
    assert pushes.calls == []


async def test_two_failed_jobs_in_a_row_send_exactly_one_push(pushes, clock):
    await service.on_finished(_job(id=uuid.UUID(int=1)))
    clock.now += 30
    await service.on_finished(_job(id=uuid.UUID(int=2), status="timed_out"))
    assert pushes.kinds() == ["run_failed"]
    assert pushes.calls[0]["refs"]["job"] == str(uuid.UUID(int=1))


async def test_a_suppressed_failure_is_logged_with_its_job(pushes, clock, caplog):
    await service.on_finished(_job(id=uuid.UUID(int=1)))
    caplog.set_level(logging.DEBUG, logger="app.jobs.service")
    caplog.clear()
    await service.on_finished(_job(id=uuid.UUID(int=2)))
    assert any(str(uuid.UUID(int=2)) in r.getMessage() for r in caplog.records)


async def test_a_failure_after_the_window_pushes_again(pushes, clock):
    await service.on_finished(_job(id=uuid.UUID(int=1)))
    clock.now += WINDOW_S - 1
    await service.on_finished(_job(id=uuid.UUID(int=2)))
    assert len(pushes.calls) == 1
    clock.now += 2
    await service.on_finished(_job(id=uuid.UUID(int=3)))
    assert [c["refs"]["job"] for c in pushes.calls] == [
        str(uuid.UUID(int=1)),
        str(uuid.UUID(int=3)),
    ]


async def test_a_suppressed_failure_does_not_extend_the_window(pushes, clock):
    await service.on_finished(_job(id=uuid.UUID(int=1)))
    clock.now += WINDOW_S - 60
    await service.on_finished(_job(id=uuid.UUID(int=2)))
    clock.now += 120
    await service.on_finished(_job(id=uuid.UUID(int=3)))
    assert len(pushes.calls) == 2


async def test_a_failure_whose_push_did_not_go_out_does_not_start_the_window(pushes, clock):
    pushes.sent = False
    await service.on_finished(_job(id=uuid.UUID(int=1)))
    pushes.sent = True
    clock.now += 10
    await service.on_finished(_job(id=uuid.UUID(int=2)))
    assert len(pushes.calls) == 2
    clock.now += 10
    await service.on_finished(_job(id=uuid.UUID(int=3)))
    assert len(pushes.calls) == 2


async def test_a_suppressed_automation_or_bake_off_failure_never_touches_the_window(pushes, clock):
    await service.on_finished(_job(requested_by="automation-run:abc"))
    await service.on_finished(_job(requested_by=f"{store.BAKEOFF_PREFIX}abc12345"))
    await service.on_finished(_job(id=uuid.UUID(int=3)))
    assert pushes.kinds() == ["run_failed"]


@pytest.mark.parametrize(
    "other",
    [
        _job(status="needs_input", requested_by="console", meta={"question": "Which repo?"}),
        _job(status="paused", requested_by="mcp", meta={"pause_reason": "timed_out"}),
        _job(status="succeeded", requested_by="mcp", notify=True, result="All good."),
    ],
    ids=["question", "pause", "done"],
)
async def test_a_question_pause_or_done_alert_is_never_suppressed_by_a_failure(
    pushes, clock, other
):
    await service.on_finished(_job(id=uuid.UUID(int=1)))
    clock.now += 5
    await service.on_finished(other)
    assert len(pushes.calls) == 2
    assert pushes.calls[1]["refs"]["job"] == str(JOB_ID)


@pytest.mark.parametrize(
    "other",
    [
        _job(status="needs_input", requested_by="console", meta={"question": "Which repo?"}),
        _job(status="paused", requested_by="mcp", meta={"pause_reason": "timed_out"}),
        _job(status="succeeded", requested_by="mcp", notify=True, result="All good."),
    ],
    ids=["question", "pause", "done"],
)
async def test_a_question_pause_or_done_alert_does_not_start_the_failure_window(
    pushes, clock, other
):
    await service.on_finished(other)
    clock.now += 5
    await service.on_finished(_job(id=uuid.UUID(int=2)))
    assert len(pushes.calls) == 2
    assert pushes.calls[1]["kind"] == "run_failed"
    assert pushes.calls[1]["refs"]["job"] == str(uuid.UUID(int=2))
