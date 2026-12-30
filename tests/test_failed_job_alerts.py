"""A failed or timed-out job alerts whoever started it, and a job that works again clears it."""

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.jobs import service, store

JOB_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
SESSION = "session:22222222-2222-2222-2222-222222222222"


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


def _failure(n, **overrides):
    return _job(id=uuid.UUID(int=n), **overrides)


OTHER_ALERTS = [
    _job(status="needs_input", requested_by="console", meta={"question": "Which repo?"}),
    _job(status="paused", requested_by="mcp", meta={"pause_reason": "timed_out"}),
    _job(status="succeeded", requested_by="mcp", notify=True, result="All good."),
    _job(
        status="succeeded",
        requested_by="mcp",
        notify=True,
        params={"repo": "tharpep/sazed"},
        meta={
            "pr_url": "https://github.com/tharpep/sazed/pull/5",
            "pr_number": 5,
            "pr_draft": True,
        },
    ),
]
OTHER_ALERT_IDS = ["question", "pause", "done", "draft pr"]


class Pushes:
    """Records each notify_simple call and each failure cleared."""

    def __init__(self):
        self.calls = []
        self.cleared = []

    async def __call__(self, kind, title, body, refs=None, **kwargs):
        self.calls.append({"kind": kind, "title": title, "body": body, "refs": refs})
        return True

    async def clear(self, kinds, subject):
        self.cleared.append((kinds, subject))

    def kinds(self):
        return [c["kind"] for c in self.calls]

    def jobs(self):
        return [c["refs"]["job"] for c in self.calls]


@pytest.fixture
def pushes(monkeypatch):
    pushes = Pushes()

    async def no_card(job_id):
        return None

    pushes.notes = MagicMock()
    monkeypatch.setattr(service, "notify_simple", pushes)
    monkeypatch.setattr(service.buzzes, "cleared", pushes.clear)
    monkeypatch.setattr(service, "_save_to_kb", AsyncMock())
    monkeypatch.setattr(service.learning, "record", AsyncMock())
    monkeypatch.setattr(service, "_schedule_session_note", pushes.notes)
    monkeypatch.setattr(service, "_notify_bakeoff_done", AsyncMock())
    monkeypatch.setattr(store, "card_for_job", no_card)
    return pushes


@pytest.mark.parametrize("status", ["failed", "timed_out"])
@pytest.mark.parametrize("requested_by", ["mcp", "console", "think", "claude:abc"])
def test_a_failed_job_notifies_whoever_started_it(status, requested_by):
    assert service.should_notify(_job(status=status, requested_by=requested_by)) is True


@pytest.mark.parametrize("status", ["failed", "timed_out"])
def test_a_chat_still_waiting_reads_the_failure_in_its_tool_result_so_nothing_notifies(status):
    assert service.should_notify(_job(status=status, requested_by=SESSION)) is False


@pytest.mark.parametrize("status", ["failed", "timed_out"])
def test_a_chat_that_handed_off_is_notified_of_the_failure(status):
    assert service.should_notify(_job(status=status, requested_by=SESSION, notify=True)) is True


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
async def test_finishing_a_failed_job_sends_one_run_failed_push(pushes, status):
    await service.on_finished(_job(status=status, error="boom"))
    (call,) = pushes.calls
    assert call["kind"] == "run_failed"
    assert call["refs"]["job"] == str(JOB_ID)
    assert "boom" in call["body"]


async def test_a_failure_for_a_waiting_chat_sends_no_push_and_no_session_note(pushes):
    await service.on_finished(_job(requested_by=SESSION))
    assert pushes.calls == []
    pushes.notes.assert_not_called()


async def test_a_failure_for_a_chat_that_handed_off_pushes_and_posts_the_note(pushes):
    job = _job(requested_by=SESSION, notify=True)
    await service.on_finished(job)
    assert pushes.kinds() == ["run_failed"]
    pushes.notes.assert_called_once_with(job)


async def test_a_failure_for_mcp_posts_the_session_note_call_as_before(pushes):
    job = _job(requested_by="mcp")
    await service.on_finished(job)
    pushes.notes.assert_called_once_with(job)


async def test_a_failed_automation_job_sends_no_push(pushes):
    await service.on_finished(_job(requested_by="automation-run:abc"))
    assert pushes.calls == []


async def test_a_failed_bake_off_arm_sends_no_failure_push_only_the_bake_off_ping(
    pushes, monkeypatch
):
    pinged = AsyncMock()
    monkeypatch.setattr(service, "_notify_bakeoff_done", pinged)
    await service.on_finished(_job(requested_by=f"{store.BAKEOFF_PREFIX}abc12345"))
    assert pushes.calls == []
    pinged.assert_awaited_once_with("abc12345")


async def test_a_job_that_succeeded_for_mcp_still_sends_nothing(pushes):
    await service.on_finished(_job(status="succeeded", result="done", requested_by="mcp"))
    assert pushes.calls == []


async def test_every_failed_job_asks_to_be_told(pushes):
    for n in (1, 2, 3):
        await service.on_finished(_failure(n))
    assert pushes.jobs() == [str(uuid.UUID(int=n)) for n in (1, 2, 3)]


@pytest.mark.parametrize("other", OTHER_ALERTS, ids=OTHER_ALERT_IDS)
async def test_another_alert_after_a_failure_still_goes_out(pushes, other):
    await service.on_finished(_failure(1))
    await service.on_finished(other)
    assert len(pushes.calls) == 2


PR_JOB = {"params": {"repo": "Tharpep/Sazed"}, "meta": {"pr_number": 5}}


@pytest.mark.parametrize(
    ("job", "subject"),
    [({}, f"job:{JOB_ID}"), (PR_JOB, "pr:tharpep/sazed#5")],
    ids=["job", "pull request"],
)
async def test_a_job_that_succeeds_clears_its_failure(pushes, job, subject):
    await service.on_finished(_job(status="succeeded", result="done", **job))
    assert pushes.cleared == [(["run_failed"], subject)]


@pytest.mark.parametrize(
    "job",
    [
        {"status": "failed"},
        {"status": "paused", "meta": {"pause_reason": "timed_out"}},
        {
            "status": "succeeded",
            "params": PR_JOB["params"],
            "meta": {"pr_number": 5, "pr_draft": True},
        },
    ],
    ids=["failed", "paused", "draft"],
)
async def test_a_job_that_did_not_succeed_clears_nothing(pushes, job):
    await service.on_finished(_job(**job))
    assert pushes.cleared == []


async def test_carrying_on_with_a_paused_job_clears_its_failure(pushes, monkeypatch):
    paused = _job(status="paused", meta={"pause_reason": "timed_out"})
    monkeypatch.setattr(store, "get_job", AsyncMock(return_value=paused))
    monkeypatch.setattr(service, "create_follow_up", AsyncMock(return_value={"id": "next"}))
    assert await service.resume_job(JOB_ID, "console") == {"id": "next"}
    assert pushes.cleared == [(["run_failed"], f"job:{JOB_ID}")]
