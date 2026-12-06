"""A session that goes quiet mid-work alerts once (card c19b14b6, slice 2, part B).

The reaper's pass alerts when a session's card is in progress, the session was last seen
mid-turn (running, no open question), it has not ended, and it has been silent for over
settings.session_quiet_alert_s. It alerts once per silence: the same last_heard_at never alerts
twice.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.board import dispatch
from app.board import service as board
from app.config import Settings, settings
from app.jobs import reaper, service, store
from app.sessions import quiet
from app.sessions import service as sessions

CARD_UUID = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
CARD_ID = f"item:{CARD_UUID}"
HOUR = timedelta(hours=1)


def _ago(delta):
    return datetime.now(UTC) - delta


def _session(**overrides):
    row = {
        "session_id": "11111111-1111-1111-1111-111111111111",
        "host": "desktop",
        "cwd": "/work/sazed",
        "repo": "tharpep/sazed",
        "branch": "feature/c19b14b6-failure-alerts-slice-2",
        "card_id": CARD_UUID,
        "role": None,
        "started_at": _ago(5 * HOUR),
        "last_heard_at": _ago(3 * HOUR),
        "ended_at": None,
        "state": "running",
        "doing": "writing tests",
        "doing_source": "task",
        "doing_ts": 100.0,
        "question": None,
        "question_agent": None,
        "question_ts": None,
        "question_seq": None,
        "cleared_ts": None,
        "cleared_seq": None,
    }
    return row | overrides


def _card(stage="doing", **overrides):
    card = {
        "id": CARD_ID,
        "kind": "item",
        "title": "Failure alerts, slice 2",
        "stage": stage,
        "session_link": None,
    }
    return card | overrides


class Board:
    """What board.read() returns: its cards, the live sessions, and each session's link worked
    out the way the board does it."""

    def __init__(self):
        self.cards = [_card()]
        self.sessions = [_session()]
        self.fail = None

    async def read(self, *args, **kwargs):
        if self.fail:
            raise self.fail
        candidates = sessions.candidates_from_cards(self.cards)
        links = {s["session_id"]: sessions.link(s, candidates) for s in self.sessions}
        return sessions.BoardRead(self.cards, self.sessions, links)


class Pushes:
    def __init__(self):
        self.calls = []
        self.fail = None

    async def __call__(self, kind, title, body, refs=None, **kwargs):
        if self.fail:
            raise self.fail
        self.calls.append({"kind": kind, "title": title, "body": body, "refs": refs})
        return True


@pytest.fixture
def pushes(monkeypatch):
    pushes = Pushes()
    monkeypatch.setattr(quiet, "notify_simple", pushes)
    return pushes


@pytest.fixture
def the_board(monkeypatch):
    """quiet._alerted maps a session id to the last_heard_at it already alerted for."""
    the_board = Board()
    monkeypatch.setattr(board, "read", the_board.read)
    monkeypatch.setattr(quiet, "_alerted", {})
    return the_board


@pytest.fixture
def jobs(monkeypatch):
    """Job and dispatch reaping, with one reaped job and nothing else."""
    seen = {"finished": [], "dispatch": []}

    async def expire_stale(silent_only=False):
        return [{"id": uuid.UUID(int=7), "status": "timed_out", "error": "lost"}]

    async def on_finished(job):
        seen["finished"].append(job["id"])

    async def reap_silent(grace_s):
        seen["dispatch"].append(grace_s)
        return []

    monkeypatch.setattr(store, "expire_stale", expire_stale)
    monkeypatch.setattr(service, "on_finished", on_finished)
    monkeypatch.setattr(dispatch, "reap_silent", reap_silent)
    return seen


async def test_a_running_session_silent_for_hours_on_a_card_in_progress_alerts_once(
    the_board, pushes, jobs
):
    await reaper.reap_once()
    (call,) = pushes.calls
    assert call["kind"] == "run_failed"
    assert call["refs"]["card"] == str(CARD_UUID)
    assert "Failure alerts, slice 2" in f"{call['title']} {call['body']}"


async def test_each_quiet_session_alerts_for_its_own_card(the_board, pushes, jobs):
    other_card = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
    the_board.cards.append(_card(id=f"item:{other_card}", title="Another card"))
    the_board.sessions.append(
        _session(session_id="22222222-2222-2222-2222-222222222222", card_id=other_card)
    )
    await reaper.reap_once()
    assert sorted(c["refs"]["card"] for c in pushes.calls) == sorted(
        [str(CARD_UUID), str(other_card)]
    )


@pytest.mark.parametrize(
    ("session", "card_stage"),
    [
        ({"state": "idle"}, "doing"),
        ({"question": "Merge it?", "question_ts": 100.0, "question_seq": 1}, "doing"),
        ({"state": "ended", "ended_at": _ago(3 * HOUR)}, "doing"),
        ({"card_id": None, "branch": "main"}, "doing"),
        ({}, "next"),
        ({}, "needs_me"),
        ({}, "done"),
        ({"card_id": uuid.UUID(int=99)}, "doing"),
        ({"last_heard_at": _ago(timedelta(minutes=10))}, "doing"),
        ({"last_heard_at": _ago(timedelta(seconds=7000))}, "doing"),
    ],
    ids=[
        "idle",
        "open question",
        "ended",
        "no card",
        "card next",
        "card needs me",
        "card done",
        "card not on the board",
        "heard ten minutes ago",
        "silent just under two hours",
    ],
)
async def test_no_alert_unless_every_condition_holds(the_board, pushes, jobs, session, card_stage):
    the_board.cards = [_card(card_stage)]
    the_board.sessions = [_session(**session)]
    await reaper.reap_once()
    assert pushes.calls == []


async def test_a_question_that_was_answered_is_not_an_open_question(the_board, pushes, jobs):
    the_board.sessions = [
        _session(question="Merge it?", question_ts=100.0, question_seq=1, cleared_ts=200.0)
    ]
    await reaper.reap_once()
    assert len(pushes.calls) == 1


async def test_silent_just_over_two_hours_alerts(the_board, pushes, jobs):
    the_board.sessions = [_session(last_heard_at=_ago(timedelta(seconds=7400)))]
    await reaper.reap_once()
    assert len(pushes.calls) == 1


def test_the_quiet_limit_is_a_setting_that_defaults_to_two_hours():
    assert Settings(_env_file=None).session_quiet_alert_s == 7200


async def test_the_quiet_limit_follows_the_setting(the_board, pushes, jobs, monkeypatch):
    the_board.sessions = [_session(last_heard_at=_ago(timedelta(minutes=10)))]
    await reaper.reap_once()
    assert pushes.calls == []
    monkeypatch.setattr(settings, "session_quiet_alert_s", 300)
    await reaper.reap_once()
    assert len(pushes.calls) == 1


async def test_the_same_silence_alerts_once_across_passes(the_board, pushes, jobs):
    await reaper.reap_once()
    await reaper.reap_once()
    await reaper.reap_once()
    assert len(pushes.calls) == 1


async def test_a_session_heard_again_that_goes_quiet_again_alerts_again(the_board, pushes, jobs):
    await reaper.reap_once()
    assert len(pushes.calls) == 1

    the_board.sessions = [_session(last_heard_at=_ago(timedelta(minutes=5)))]
    await reaper.reap_once()
    assert len(pushes.calls) == 1

    the_board.sessions = [_session(last_heard_at=_ago(4 * HOUR))]
    await reaper.reap_once()
    await reaper.reap_once()
    assert len(pushes.calls) == 2


async def test_one_session_alerting_does_not_silence_another(the_board, pushes, jobs):
    await reaper.reap_once()
    the_board.sessions.append(_session(session_id="22222222-2222-2222-2222-222222222222"))
    await reaper.reap_once()
    assert len(pushes.calls) == 2


async def test_a_failing_quiet_pass_does_not_stop_job_or_dispatch_reaping(the_board, pushes, jobs):
    the_board.fail = RuntimeError("db down")
    assert await reaper.reap_once() is True
    assert jobs["finished"] == [uuid.UUID(int=7)]
    assert jobs["dispatch"] == [settings.dispatch_heartbeat_grace_s]


async def test_a_push_that_raises_does_not_stop_job_or_dispatch_reaping(the_board, pushes, jobs):
    pushes.fail = RuntimeError("gateway down")
    assert await reaper.reap_once() is True
    assert jobs["finished"] == [uuid.UUID(int=7)]
    assert jobs["dispatch"] == [settings.dispatch_heartbeat_grace_s]


async def test_a_failing_job_pass_does_not_stop_the_quiet_pass(
    the_board, pushes, jobs, monkeypatch
):
    async def broken(silent_only=False):
        raise RuntimeError("db down")

    monkeypatch.setattr(store, "expire_stale", broken)
    assert await reaper.reap_once() is False
    assert len(pushes.calls) == 1
