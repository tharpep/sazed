"""`live.summary()` wires the real stores into `assemble()`.

`assemble()` has its own tests in test_board_live.py. These fake every store `summary()` reads
and pin what it asks each one for, what reaches the payload and what happens when one fails.
"""

import asyncio
import logging
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.board import dispatch as dispatch_store
from app.board import live
from app.routers import board as router

JOB_A = str(uuid.uuid4())
JOB_B = str(uuid.uuid4())
SOURCES = [
    "command",
    "session_events",
    "job_events",
    "automations",
    "held",
    "confirmations",
    "projects",
    "plans",
]


class Row(tuple):
    """A `(job_id, at)` row that also answers to its column names, as an asyncpg record does."""

    def __new__(cls, job_id: uuid.UUID, at: datetime):
        return super().__new__(cls, (job_id, at))

    def __getitem__(self, key):
        if isinstance(key, str):
            return super().__getitem__({"job_id": 0, "at": 1}[key])
        return super().__getitem__(key)


def session(session_id: str, state: str = "running", question: dict | None = None) -> dict:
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
        "question": question,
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


def dispatch(running_ago: float = 30) -> dict:
    return {
        "kind": "dispatch",
        "plan": "plan-x",
        "task": "t1",
        "title": "Dispatch task",
        "line": "working",
        "steps": [],
        "heartbeat_at": None,
        "elapsed_s": 5,
        "running_since": time.time() - running_ago,
    }


def asking_card() -> dict:
    return {
        "id": "item:card-1",
        "kind": "item",
        "title": "Pick a strategy",
        "stage": "needs_me",
        "next": "Answer its question",
        "updated_at": datetime.now(UTC) - timedelta(minutes=30),
        "repo": "sazed",
        "job_id": JOB_B,
        "question": "Merge or squash?",
    }


class Stores:
    """Fakes for every source `summary()` reads, recording what each was asked."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.command = {"needs": [], "working": [], "sessions": [], "plans_to_approve": []}
        self.session_events: list[dict] = []
        self.job_events: dict[str, list[dict]] = {}
        self.dispatch_steps: dict[tuple[str, str], list[dict]] = {}
        self.runs: list[dict] = []
        self.held: list[dict] = []
        self.confirmations = 0
        self.projects: list[dict] = []
        self.plans: list[dict] = []
        self.failing: set[str] = set()
        self.slow_confirmations_s = 0.0
        self.reads_finished_at = 0.0
        self.events_since_calls: list[tuple[list[str], float]] = []
        self.event_time_calls: list[tuple[list[uuid.UUID], datetime]] = []
        self.recent_event_calls: list[tuple[uuid.UUID, int]] = []
        self.step_calls: list[dict] = []
        self.list_plans_states: list[str | None] = []

        def check(name: str) -> None:
            if name in self.failing:
                raise RuntimeError(f"{name} is down")

        async def command_summary():
            check("command")
            return self.command

        async def events_since(ids, since):
            check("session_events")
            self.events_since_calls.append((list(ids), since))
            return self.session_events

        async def event_times_since(job_ids, since):
            check("job_events")
            self.event_time_calls.append((list(job_ids), since))
            return [
                Row(uuid.UUID(j), e["at"])
                for j, events in self.job_events.items()
                for e in events
                if uuid.UUID(j) in job_ids
            ]

        async def get_recent_events(job_id, limit):
            self.recent_event_calls.append((job_id, limit))
            return []

        async def steps_since(starts):
            self.step_calls.append(dict(starts))
            return {k: v for k, v in self.dispatch_steps.items() if k in starts}

        async def running_runs():
            check("automations")
            return self.runs

        async def pending_held():
            check("held")
            return self.held

        async def confirmations_pending():
            check("confirmations")
            if self.slow_confirmations_s:
                await asyncio.sleep(self.slow_confirmations_s)
                self.reads_finished_at = time.time()
            return self.confirmations

        async def list_projects():
            check("projects")
            return self.projects

        async def list_plans(state=None):
            check("plans")
            self.list_plans_states.append(state)
            return self.plans

        monkeypatch.setattr(live.command, "summary", command_summary)
        monkeypatch.setattr(live.sessions, "events_since", events_since)
        monkeypatch.setattr(live.jobs, "event_times_since", event_times_since)
        monkeypatch.setattr(live.jobs, "get_recent_events", get_recent_events)
        monkeypatch.setattr(dispatch_store, "steps_since", steps_since)
        monkeypatch.setattr(live.automations, "running_runs", running_runs)
        monkeypatch.setattr(live.record, "pending_held", pending_held)
        monkeypatch.setattr(live.record, "confirmations_pending", confirmations_pending)
        monkeypatch.setattr(live.projects, "list_projects", list_projects)
        monkeypatch.setattr(live.plans, "list_plans", list_plans)

    def fill(self) -> None:
        """One of everything, so each source adds something a failure would take away."""
        now = datetime.now(UTC)
        self.command = {
            "needs": [asking_card()],
            "working": [job(JOB_A, "Job A")],
            "sessions": [
                session(
                    "live-1",
                    question={"text": "Which branch?", "agent_id": None, "asked_at": now},
                )
            ],
            "plans_to_approve": [],
        }
        self.session_events = [
            {"session_id": "live-1", "ts": now.timestamp() - 2},
            {"session_id": "live-1", "ts": now.timestamp() - 3},
        ]
        self.job_events = {JOB_A: [{"at": now - timedelta(seconds=2)}] * 3}
        self.runs = [{"id": "run-1", "name": "Nightly sync", "started_at": now}]
        self.held = [{"id": "h1", "title": "Push to main", "created_at": now}]
        self.confirmations = 2
        self.projects = [{"slug": "board", "title": "Board", "tier": "active", "workstreams": []}]
        self.plans = [
            {
                "slug": "map-1",
                "title": "Map one",
                "state": "active",
                "last_saved_at": datetime(2026, 12, 18, tzinfo=UTC),
            }
        ]


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> Stores:
    return Stores(monkeypatch)


def by_id(units: list[dict]) -> dict[str, dict]:
    return {u["id"]: u for u in units}


def kinds(payload: dict) -> set[str]:
    return {n["kind"] for n in payload["needs_you"]}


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
    assert since <= datetime.fromisoformat(payload["now"]).timestamp() - 300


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


async def test_job_event_times_are_read_once_for_every_working_job(stores):
    stores.command["working"] = [job(JOB_A, "Job A"), dispatch(), job(JOB_B, "Job B")]

    await live.summary()

    [(ids, _)] = stores.event_time_calls
    assert sorted(ids) == sorted([uuid.UUID(JOB_A), uuid.UUID(JOB_B)])
    assert all(isinstance(i, uuid.UUID) for i in ids)


async def test_job_event_times_are_read_from_five_minutes_before_now(stores):
    stores.command["working"] = [job(JOB_A, "Job A")]

    payload = await live.summary()

    [(_, since)] = stores.event_time_calls
    assert isinstance(since, datetime)
    assert since.tzinfo is not None
    now = datetime.fromisoformat(payload["now"])
    assert since <= now - timedelta(seconds=300)
    assert since >= now - timedelta(seconds=305)


async def test_job_events_are_not_read_one_job_at_a_time(stores):
    stores.command["working"] = [job(JOB_A, "Job A"), job(JOB_B, "Job B")]

    await live.summary()

    assert stores.recent_event_calls == []


async def test_job_event_times_are_keyed_by_job_id(stores):
    stores.command["working"] = [job(JOB_A, "Job A"), job(JOB_B, "Job B")]
    recent = datetime.now(UTC) - timedelta(seconds=2)
    stores.job_events = {
        JOB_A: [{"at": recent}, {"at": recent}],
        JOB_B: [{"at": recent}] * 3,
    }

    payload = await live.summary()

    units = by_id(payload["running"])
    assert units[JOB_A]["pulse"][-1] == 2
    assert units[JOB_B]["pulse"][-1] == 3


async def test_a_job_with_no_event_rows_has_a_flat_pulse(stores):
    stores.command["working"] = [job(JOB_A, "Job A"), job(JOB_B, "Job B")]
    stores.job_events = {JOB_A: [{"at": datetime.now(UTC) - timedelta(seconds=2)}]}

    payload = await live.summary()

    assert sum(by_id(payload["running"])[JOB_B]["pulse"]) == 0


async def test_dispatch_steps_are_read_once_from_when_each_task_started(stores):
    task = dispatch(running_ago=240)
    stores.command["working"] = [task]

    await live.summary()

    [starts] = stores.step_calls
    assert starts == {("plan-x", "t1"): task["running_since"]}


async def test_dispatch_steps_become_that_tasks_pulse(stores):
    now = datetime.now(UTC).timestamp()
    stores.command["working"] = [dispatch()]
    stores.dispatch_steps = {
        ("plan-x", "t1"): [{"ts": now - 2}, {"ts": now - 3}, {"ts": now - 100}],
        ("plan-y", "other"): [{"ts": now - 1}],
    }

    payload = await live.summary()

    (unit,) = payload["running"]
    assert unit["kind"] == "dispatch"
    assert unit["pulse"][-1] == 2
    assert sum(unit["pulse"]) == 3


async def test_no_dispatch_tasks_reads_no_dispatch_steps(stores):
    stores.command["working"] = [job(JOB_A, "Job A")]

    await live.summary()

    assert all(starts == {} for starts in stores.step_calls)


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
    assert all(ids == [] for ids, _ in stores.event_time_calls)
    assert payload["running"] == []
    assert payload["needs_you"] == []
    assert payload["projects"] == []
    assert payload["maps"] == []
    assert payload["degraded"] == []
    assert datetime.fromisoformat(payload["now"]).tzinfo is not None


async def test_an_empty_command_summary_still_gives_a_payload(stores):
    payload = await live.summary()

    assert stores.events_since_calls[0][0] == []
    assert set(payload) == {"now", "needs_you", "running", "projects", "maps", "degraded"}


async def test_now_is_taken_once_after_every_read_has_finished(stores):
    stores.command["sessions"] = [session("live-1")]
    stores.slow_confirmations_s = 0.15

    payload = await live.summary()

    assert stores.reads_finished_at > 0
    assert datetime.fromisoformat(payload["now"]).timestamp() >= stores.reads_finished_at


async def test_one_now_dates_the_payload_and_the_unit_ages(stores):
    stores.command["sessions"] = [session("live-1")]
    stores.slow_confirmations_s = 0.15

    payload = await live.summary()

    now = datetime.fromisoformat(payload["now"])
    heard = stores.command["sessions"][0]["last_heard_at"]
    (unit,) = payload["running"]
    assert unit["quiet_s"] == int((now - heard).total_seconds())
    assert unit["elapsed_s"] == int(
        (now - stores.command["sessions"][0]["started_at"]).total_seconds()
    )


async def test_a_healthy_read_reports_nothing_degraded(stores):
    stores.fill()

    payload = await live.summary()

    assert payload["degraded"] == []


def lost_by(source: str, payload: dict) -> None:
    """What each source feeds, so a failed one leaves exactly that missing and the rest shown."""
    units = by_id(payload["running"])
    assert ("run-1" in units) is (source != "automations")
    assert ("held" in kinds(payload)) is (source != "held")
    assert ("confirmations" in kinds(payload)) is (source != "confirmations")
    assert bool(payload["projects"]) is (source != "projects")
    assert bool(payload["maps"]) is (source != "plans")
    assert ("job" in kinds(payload)) is (source != "command")
    assert ("question" in kinds(payload)) is (source != "command")
    assert ("live-1" in units) is (source != "command")
    assert (JOB_A in units) is (source != "command")


@pytest.mark.parametrize("source", SOURCES)
async def test_a_failing_source_is_named_and_the_rest_of_the_panel_still_shows(stores, source):
    stores.fill()
    stores.failing = {source}

    payload = await live.summary()

    assert payload["degraded"] == [source]
    lost_by(source, payload)


async def test_a_failing_command_keeps_held_confirmations_automations_projects_and_maps(stores):
    stores.fill()
    stores.failing = {"command"}

    payload = await live.summary()

    assert kinds(payload) == {"held", "confirmations"}
    assert [u["id"] for u in payload["running"]] == ["run-1"]
    assert [p["slug"] for p in payload["projects"]] == ["board"]
    assert [m["slug"] for m in payload["maps"]] == ["map-1"]


async def test_failing_session_events_leave_session_units_with_flat_pulses(stores):
    stores.fill()
    stores.failing = {"session_events"}

    payload = await live.summary()

    units = by_id(payload["running"])
    assert units["live-1"]["pulse"] == [0] * 12
    assert units[JOB_A]["pulse"][-1] == 3
    assert "question" in kinds(payload)


async def test_failing_job_events_leave_the_job_with_a_flat_pulse(stores):
    stores.fill()
    stores.failing = {"job_events"}

    payload = await live.summary()

    units = by_id(payload["running"])
    assert units[JOB_A]["pulse"] == [0] * 12
    assert units["live-1"]["pulse"][-1] == 2


async def test_a_failed_confirmations_read_counts_as_none(stores):
    stores.fill()
    stores.failing = {"confirmations"}

    payload = await live.summary()

    assert "confirmations" not in kinds(payload)
    assert "held" in kinds(payload)


async def test_several_failing_sources_are_all_named(stores):
    stores.fill()
    stores.failing = {"held", "plans", "automations"}

    payload = await live.summary()

    assert sorted(payload["degraded"]) == ["automations", "held", "plans"]
    assert payload["maps"] == []
    assert "run-1" not in by_id(payload["running"])
    assert "question" in kinds(payload)


async def test_every_source_failing_still_gives_an_empty_payload(stores):
    stores.fill()
    stores.failing = set(SOURCES)

    payload = await live.summary()

    assert sorted(payload["degraded"]) == sorted(SOURCES)
    assert payload["needs_you"] == []
    assert payload["running"] == []
    assert payload["projects"] == []
    assert payload["maps"] == []
    assert datetime.fromisoformat(payload["now"]).tzinfo is not None


@pytest.mark.parametrize("source", SOURCES)
async def test_each_failure_is_logged_once_as_a_warning_naming_its_source(stores, caplog, source):
    stores.fill()
    stores.failing = {source}

    with caplog.at_level(logging.WARNING):
        await live.summary()

    named = [r for r in caplog.records if r.levelno == logging.WARNING and source in r.getMessage()]
    assert len(named) == 1


async def test_a_healthy_read_logs_no_warning(stores, caplog):
    stores.fill()

    with caplog.at_level(logging.WARNING):
        await live.summary()

    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(router.router, prefix="/board")
    return TestClient(app)


def test_get_board_live_answers_200_when_command_summary_raises(stores, client):
    stores.fill()
    stores.failing = {"command"}

    response = client.get("/board/live")

    assert response.status_code == 200
    body = response.json()
    assert body["degraded"] == ["command"]
    assert {n["kind"] for n in body["needs_you"]} == {"held", "confirmations"}


@pytest.mark.parametrize("source", SOURCES)
def test_get_board_live_answers_200_whichever_source_fails(stores, client, source):
    stores.fill()
    stores.failing = {source}

    response = client.get("/board/live")

    assert response.status_code == 200
    assert response.json()["degraded"] == [source]
