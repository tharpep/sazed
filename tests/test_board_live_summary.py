"""`live.summary()` wires the real stores into `assemble()`.

`assemble()` has its own tests in test_board_live.py. These fake every store `summary()` reads
and pin what it asks each one for and what reaches the payload.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.board import live

JOB_A = str(uuid.uuid4())
JOB_B = str(uuid.uuid4())


def session(session_id: str, state: str = "running") -> dict:
    now = datetime.now(UTC)
    return {
        "session_id": session_id,
        "state": state,
        "status": state,
        "repo": "sazed",
        "branch": "main",
        "card": None,
        "project": None,
        "doing": None,
        "question": None,
        "started_at": now - timedelta(seconds=90),
        "last_heard_at": now,
    }


def job(job_id: str, title: str) -> dict:
    return {
        "kind": "job",
        "job_id": job_id,
        "title": title,
        "status": "running",
        "steps": ["reading"],
        "elapsed_s": 60,
    }


def dispatch() -> dict:
    return {
        "kind": "dispatch",
        "plan": "plan-x",
        "task": "t1",
        "title": "Dispatch task",
        "line": "working",
        "steps": [],
        "heartbeat_at": None,
        "elapsed_s": 30,
    }


class Stores:
    """Fakes for every source `summary()` reads, recording what each was asked."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.command = {"needs": [], "working": [], "sessions": [], "plans_to_approve": []}
        self.session_events: list[dict] = []
        self.job_events: dict[str, list[dict]] = {}
        self.runs: list[dict] = []
        self.held: list[dict] = []
        self.confirmations = 0
        self.projects: list[dict] = []
        self.plans: list[dict] = []
        self.events_since_calls: list[tuple[list[str], float]] = []
        self.job_event_calls: list[tuple[uuid.UUID, int]] = []
        self.list_plans_states: list[str | None] = []

        async def command_summary():
            return self.command

        async def events_since(ids, since):
            self.events_since_calls.append((list(ids), since))
            return self.session_events

        async def get_recent_events(job_id, limit):
            self.job_event_calls.append((job_id, limit))
            return self.job_events.get(str(job_id), [])

        async def running_runs():
            return self.runs

        async def pending_held():
            return self.held

        async def confirmations_pending():
            return self.confirmations

        async def list_projects():
            return self.projects

        async def list_plans(state=None):
            self.list_plans_states.append(state)
            return self.plans

        monkeypatch.setattr(live.command, "summary", command_summary)
        monkeypatch.setattr(live.sessions, "events_since", events_since)
        monkeypatch.setattr(live.jobs, "get_recent_events", get_recent_events)
        monkeypatch.setattr(live.automations, "running_runs", running_runs)
        monkeypatch.setattr(live.record, "pending_held", pending_held)
        monkeypatch.setattr(live.record, "confirmations_pending", confirmations_pending)
        monkeypatch.setattr(live.projects, "list_projects", list_projects)
        monkeypatch.setattr(live.plans, "list_plans", list_plans)


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> Stores:
    return Stores(monkeypatch)


def by_id(units: list[dict]) -> dict[str, dict]:
    return {u["id"]: u for u in units}


async def test_session_events_are_read_for_live_sessions_only(stores):
    stores.command["sessions"] = [
        session("live-1"),
        session("gone", state="ended"),
        session("live-2"),
    ]

    await live.summary()

    [(ids, _)] = stores.events_since_calls
    assert ids == ["live-1", "live-2"]


async def test_session_events_are_read_from_five_minutes_before_now(stores):
    stores.command["sessions"] = [session("live-1")]

    before = datetime.now(UTC).timestamp()
    payload = await live.summary()
    after = datetime.now(UTC).timestamp()

    [(_, since)] = stores.events_since_calls
    assert before - 300 <= since <= after - 300
    assert since == pytest.approx(datetime.fromisoformat(payload["now"]).timestamp() - 300)


async def test_session_events_become_that_sessions_pulse(stores):
    stores.command["sessions"] = [session("live-1"), session("quiet-1")]
    stores.session_events = [
        {"session_id": "live-1", "ts": datetime.now(UTC).timestamp() - 2},
        {"session_id": "live-1", "ts": datetime.now(UTC).timestamp() - 3},
    ]

    payload = await live.summary()

    units = by_id(payload["running"])
    assert units["live-1"]["pulse"][-1] == 2
    assert sum(units["quiet-1"]["pulse"]) == 0


async def test_job_events_are_fetched_for_each_working_job_by_uuid(stores):
    stores.command["working"] = [job(JOB_A, "Job A"), dispatch(), job(JOB_B, "Job B")]

    await live.summary()

    assert stores.job_event_calls == [
        (uuid.UUID(JOB_A), live.JOB_EVENTS_READ),
        (uuid.UUID(JOB_B), live.JOB_EVENTS_READ),
    ]


async def test_job_events_are_keyed_by_job_id(stores):
    stores.command["working"] = [job(JOB_A, "Job A"), job(JOB_B, "Job B")]
    recent = datetime.now(UTC) - timedelta(seconds=2)
    stores.job_events = {
        JOB_A: [{"at": recent, "event": {}}, {"at": recent, "event": {}}],
        JOB_B: [{"at": recent, "event": {}}] * 3,
    }

    payload = await live.summary()

    units = by_id(payload["running"])
    assert units[JOB_A]["pulse"][-1] == 2
    assert units[JOB_B]["pulse"][-1] == 3


async def test_held_actions_confirmations_and_runs_reach_the_payload(stores):
    now = datetime.now(UTC)
    stores.held = [{"id": "h1", "title": "Push to main", "created_at": now}]
    stores.confirmations = 2
    stores.runs = [{"id": "run-1", "name": "Nightly sync", "started_at": now}]

    payload = await live.summary()

    needs = {n["kind"]: n for n in payload["needs_you"]}
    assert needs["held"]["title"] == "Push to main"
    assert needs["held"]["ref"] == {"approval_id": "h1"}
    assert needs["confirmations"]["title"] == "2 confirmations wait in chat"
    automation = by_id(payload["running"])["run-1"]
    assert (automation["kind"], automation["title"]) == ("automation", "Nightly sync")


async def test_projects_and_plans_reach_the_payload(stores):
    stores.projects = [
        {"slug": "board", "title": "Board", "tier": "active", "workstreams": []},
        {"slug": "old", "title": "Old", "tier": "parked", "workstreams": []},
    ]
    saved = datetime(2026, 12, 18, tzinfo=UTC)
    stores.plans = [
        {"slug": "map-1", "title": "Map one", "state": "active", "last_saved_at": saved}
    ]

    payload = await live.summary()

    assert [p["slug"] for p in payload["projects"]] == ["board"]
    assert payload["maps"] == [
        {"slug": "map-1", "title": "Map one", "updated_at": saved.isoformat()}
    ]
    assert stores.list_plans_states == ["active"]


async def test_no_live_sessions_and_no_jobs_still_gives_a_payload(stores):
    stores.command["sessions"] = [session("gone", state="ended")]

    payload = await live.summary()

    assert stores.events_since_calls[0][0] == []
    assert stores.job_event_calls == []
    assert payload["running"] == []
    assert payload["needs_you"] == []
    assert payload["projects"] == []
    assert payload["maps"] == []
    assert datetime.fromisoformat(payload["now"]).tzinfo is not None


async def test_an_empty_command_summary_still_gives_a_payload(stores):
    payload = await live.summary()

    assert stores.events_since_calls[0][0] == []
    assert set(payload) == {"now", "needs_you", "running", "projects", "maps"}
