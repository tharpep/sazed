"""`live.summary()` wires the real stores into `assemble()`.

`assemble()` has its own tests in test_board_live.py. These fake every store `summary()` reads
and pin what it asks each one for, what reaches the payload and what happens when one fails.
"""

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db
from app.board import dispatch as dispatch_store
from app.board import live
from app.board import store as board_store
from app.routers import board as router

JOB_A = str(uuid.uuid4())
JOB_B = str(uuid.uuid4())
SOURCES = [
    "command",
    "session_events",
    "job_events",
    "dispatch_steps",
    "automations",
    "held",
    "confirmations",
    "projects",
    "plans",
    "recent",
    "open_sessions",
    "helpers",
]
MID_BUCKET = datetime(2026, 12, 23, 12, 0, 10, tzinfo=UTC)
RECENT_SOURCES = ["recent_jobs", "recent_runs", "recent_sessions", "recent_dispatch"]


class Clock:
    """The one clock the fakes and `live.summary()` read. It moves only through `advance`."""

    def __init__(self) -> None:
        self.at = MID_BUCKET

    def now(self) -> datetime:
        return self.at

    def advance(self, seconds: float) -> None:
        self.at += timedelta(seconds=seconds)


clock = Clock()


class Row(tuple):
    """A `(job_id, at)` row that also answers to its column names, as an asyncpg record does."""

    def __new__(cls, job_id: uuid.UUID, at: datetime):
        return super().__new__(cls, (job_id, at))

    def __getitem__(self, key):
        if isinstance(key, str):
            return super().__getitem__({"job_id": 0, "at": 1}[key])
        return super().__getitem__(key)


def session(session_id: str, state: str = "running", question: dict | None = None) -> dict:
    now = clock.now()
    return {
        "session_id": session_id,
        "state": state,
        "status": state,
        "repo": "sazed",
        "branch": "main",
        "card": None,
        "project": None,
        "doing": None,
        "doing_source": None,
        "ended_at": None,
        "question": question,
        "started_at": now - timedelta(seconds=90),
        "working_since": now - timedelta(seconds=90),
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


def dispatch(running_ago: float = 30, task: str = "t1") -> dict:
    return {
        "kind": "dispatch",
        "plan": "plan-x",
        "task": task,
        "title": "Dispatch task",
        "line": "working",
        "steps": [],
        "heartbeat_at": None,
        "elapsed_s": 5,
        "running_since": clock.now().timestamp() - running_ago,
    }


def asking_card() -> dict:
    return {
        "id": "item:card-1",
        "kind": "item",
        "title": "Pick a strategy",
        "stage": "needs_me",
        "next": "Answer its question",
        "updated_at": clock.now() - timedelta(minutes=30),
        "repo": "sazed",
        "job_id": JOB_B,
        "question": "Merge or squash?",
    }


def finished_job(job_id: str, status: str, ago_s: float, title: str = "A finished job") -> dict:
    return {
        "id": uuid.UUID(job_id),
        "status": status,
        "title": title,
        "repo": "sazed",
        "finished_at": clock.now() - timedelta(seconds=ago_s),
    }


def finished_run(run_id: str, name: str, status: str, ago_s: float) -> dict:
    return {
        "id": run_id,
        "name": name,
        "status": status,
        "finished_at": clock.now() - timedelta(seconds=ago_s),
    }


def ended_session(
    session_id: str,
    ago_s: float,
    *,
    repo: str | None = "sazed",
    branch: str | None = "feature/live",
    card_title: str | None = None,
) -> dict:
    return {
        "session_id": session_id,
        "repo": repo,
        "branch": branch,
        "card_title": card_title,
        "ended_at": clock.now() - timedelta(seconds=ago_s),
    }


def finished_task(plan: str, task: str, state: str, ago_s: float, project: str | None = None):
    return {
        "plan": plan,
        "task": task,
        "title": f"{task}: do it",
        "state": state,
        "finished_at": clock.now() - timedelta(seconds=ago_s),
        "project": project,
    }


class EmptyPool:
    """A database holding nothing, for any read `Stores` does not fake by name."""

    async def fetch(self, sql, *args):
        return []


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
        self.finished_jobs: list[dict] = []
        self.finished_runs: list[dict] = []
        self.ended_sessions: list[dict] = []
        self.finished_dispatch: list[dict] = []
        self.recent_hours: dict[str, int] = {}
        self.reports: list[dict] = []
        self.helper_rows: list[dict] = []
        self.computers: list[dict] = []
        self.report_hours: list[int] = []
        self.helper_calls: list[tuple[list[str], float]] = []
        self.last_event_calls: list[list[uuid.UUID]] = []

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
                if uuid.UUID(j) in job_ids and e["at"] >= since
            ]

        async def last_event_times(job_ids):
            check("last_event_times")
            self.last_event_calls.append(list(job_ids))
            return [
                Row(uuid.UUID(j), max(e["at"] for e in events))
                for j, events in self.job_events.items()
                if events and uuid.UUID(j) in job_ids
            ]

        async def get_recent_events(job_id, limit):
            self.recent_event_calls.append((job_id, limit))
            return []

        async def steps_since(starts):
            check("dispatch_steps")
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
                await asyncio.sleep(0)
                clock.advance(self.slow_confirmations_s)
                self.reads_finished_at = clock.now().timestamp()
            return self.confirmations

        async def list_projects(with_lines=True):
            check("projects")
            return self.projects

        async def list_plans(state=None):
            check("plans")
            self.list_plans_states.append(state)
            return self.plans

        async def finished_since(hours):
            check("recent")
            check("recent_jobs")
            self.recent_hours["jobs"] = hours
            return self.finished_jobs

        async def finished_runs(hours):
            check("recent")
            check("recent_runs")
            self.recent_hours["runs"] = hours
            return self.finished_runs

        async def ended_since(hours):
            check("recent")
            check("recent_sessions")
            self.recent_hours["sessions"] = hours
            return self.ended_sessions

        async def dispatch_finished_since(hours):
            check("recent")
            check("recent_dispatch")
            self.recent_hours["dispatch"] = hours
            return self.finished_dispatch

        async def open_reports(hours):
            check("open_sessions")
            self.report_hours.append(hours)
            return self.reports

        async def helpers(session_ids, since):
            check("helpers")
            self.helper_calls.append((list(session_ids), since))
            return self.helper_rows

        async def computers(hours):
            check("computers")
            return self.computers

        monkeypatch.setattr(db, "_pool", EmptyPool())
        monkeypatch.setattr(live.sessions, "open_reports", open_reports)
        monkeypatch.setattr(live.sessions, "helpers", helpers)
        monkeypatch.setattr(live.sessions, "computers", computers)
        monkeypatch.setattr(live.jobs, "last_event_times", last_event_times)
        monkeypatch.setattr(clock, "at", MID_BUCKET)
        monkeypatch.setattr(live, "_now", clock.now)
        monkeypatch.setattr(live.command, "summary", command_summary)
        monkeypatch.setattr(board_store, "finished_since", finished_since)
        monkeypatch.setattr(live.automations, "finished_runs", finished_runs)
        monkeypatch.setattr(live.sessions, "ended_since", ended_since)
        monkeypatch.setattr(dispatch_store, "finished_since", dispatch_finished_since)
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
        now = clock.now()
        self.command = {
            "needs": [asking_card()],
            "working": [job(JOB_A, "Job A"), dispatch()],
            "sessions": [
                session("live-1"),
                session(
                    "ask-1",
                    question={"text": "Which branch?", "agent_id": None, "asked_at": now},
                ),
            ],
            "plans_to_approve": [],
        }
        self.session_events = [
            {"session_id": "live-1", "ts": now.timestamp() - 2},
            {"session_id": "live-1", "ts": now.timestamp() - 3},
        ]
        self.job_events = {JOB_A: [{"at": now - timedelta(seconds=2)}] * 3}
        self.dispatch_steps = {("plan-x", "t1"): [{"ts": now.timestamp() - 2}] * 4}
        self.runs = [{"id": "run-1", "name": "Nightly sync", "started_at": now}]
        self.held = [{"id": "h1", "title": "Push to main", "created_at": now}]
        self.confirmations = 2
        live_project = {"state": "active", "tier": "active", "workstreams": [], "waits": []}
        self.projects = [{"slug": "board", "title": "Board"} | live_project]
        self.plans = [
            {
                "slug": "map-1",
                "title": "Map one",
                "state": "active",
                "has_map": True,
                "last_saved_at": datetime(2026, 12, 18, tzinfo=UTC),
            }
        ]
        self.finished_jobs = [finished_job(JOB_B, "failed", 600)]
        self.finished_runs = [finished_run("run-9", "Weekly digest", "success", 1200)]
        self.ended_sessions = [ended_session("gone-1", 1800)]
        self.finished_dispatch = [finished_task("plan-x", "t9", "timed_out", 2400)]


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

    before = clock.now().timestamp()
    payload = await live.summary()
    after = clock.now().timestamp()

    [(_, since)] = stores.events_since_calls
    assert before - 300 <= since <= after - 300
    assert since <= datetime.fromisoformat(payload["now"]).timestamp() - 300


async def test_session_events_become_that_sessions_pulse(stores):
    stores.command["sessions"] = [session("live-1"), session("quiet-1")]
    stores.session_events = [
        {"session_id": "live-1", "ts": clock.now().timestamp() - 2},
        {"session_id": "live-1", "ts": clock.now().timestamp() - 3},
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
    recent = clock.now() - timedelta(seconds=2)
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
    stores.job_events = {JOB_A: [{"at": clock.now() - timedelta(seconds=2)}]}

    payload = await live.summary()

    assert sum(by_id(payload["running"])[JOB_B]["pulse"]) == 0


async def test_dispatch_steps_are_read_once_from_when_each_task_started_inside_the_window(stores):
    task = dispatch(running_ago=240)
    stores.command["working"] = [task]

    await live.summary()

    [starts] = stores.step_calls
    assert starts == {("plan-x", "t1"): task["running_since"]}


async def test_dispatch_steps_are_never_read_from_before_the_pulse_window(stores):
    inside = dispatch(running_ago=100, task="t1")
    before = dispatch(running_ago=7200, task="t2")
    stores.command["working"] = [inside, before]

    earliest = clock.now().timestamp()
    await live.summary()
    latest = clock.now().timestamp()

    [starts] = stores.step_calls
    assert starts[("plan-x", "t1")] == inside["running_since"]
    assert earliest - 300 <= starts[("plan-x", "t2")] <= latest - 300
    assert starts[("plan-x", "t2")] > before["running_since"]


async def test_dispatch_steps_become_that_tasks_pulse(stores):
    now = clock.now().timestamp()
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
    now = clock.now()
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
        {
            "slug": "map-1",
            "title": "Map one",
            "state": "active",
            "has_map": True,
            "last_saved_at": saved,
        }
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
    assert payload["recent"] == []
    assert datetime.fromisoformat(payload["now"]).tzinfo is not None


async def test_an_empty_command_summary_still_gives_a_payload(stores):
    payload = await live.summary()

    assert stores.events_since_calls[0][0] == []
    assert set(payload) == {
        "now",
        "pulse_end",
        "needs_you",
        "running",
        "paused_sessions",
        "recent",
        "last_event_at",
        "projects",
        "maps",
        "degraded",
        "computers",
        "open",
    }
    assert payload["open"] == []
    assert payload["computers"] == []
    assert payload["recent"] == []
    assert payload["paused_sessions"] == 0
    assert payload["last_event_at"] is None


async def test_now_is_taken_once_after_every_read_has_finished(stores):
    stores.command["sessions"] = [session("live-1")]
    stores.slow_confirmations_s = 0.15

    payload = await live.summary()

    assert stores.reads_finished_at > 0
    assert datetime.fromisoformat(payload["now"]).timestamp() >= stores.reads_finished_at


async def test_one_now_dates_the_payload_and_the_unit_ages(stores):
    stores.command["sessions"] = [session("live-1")]
    stores.slow_confirmations_s = 5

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
    assert bool(payload["recent"]) is (source != "recent")
    assert ("job" in kinds(payload)) is (source != "command")
    assert ("question" in kinds(payload)) is (source != "command")
    assert ("live-1" in units) is (source != "command")
    assert (JOB_A in units) is (source != "command")
    assert ("plan-x:t1" in units) is (source != "command")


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
    assert {e["kind"] for e in payload["recent"]} == {"job", "automation", "session", "dispatch"}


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


async def test_failing_dispatch_steps_leave_the_dispatch_unit_flat_and_the_panel_alone(stores):
    stores.fill()
    healthy = await live.summary()
    stores.failing = {"dispatch_steps"}

    payload = await live.summary()

    assert healthy["degraded"] == []
    assert by_id(healthy["running"])["plan-x:t1"]["pulse"][-1] == 4
    assert payload["degraded"] == ["dispatch_steps"]
    unit = by_id(payload["running"])["plan-x:t1"]
    assert unit["pulse"] == [0] * 12
    assert unit["has_activity_data"] is False
    units = by_id(payload["running"])
    assert units["live-1"]["pulse"][-1] == 2
    assert units[JOB_A]["pulse"][-1] == 3
    assert kinds(payload) == kinds(healthy)
    assert payload["recent"] == healthy["recent"]
    assert payload["projects"] == healthy["projects"]
    assert payload["maps"] == healthy["maps"]


async def test_a_healthy_read_leaves_every_unit_but_automations_with_activity_data(stores):
    stores.fill()

    payload = await live.summary()

    flags = {u["kind"]: u["has_activity_data"] for u in payload["running"]}
    assert flags == {"session": True, "job": True, "dispatch": True, "automation": False}


@pytest.mark.parametrize(
    ("source", "kind"),
    [("session_events", "session"), ("job_events", "job"), ("dispatch_steps", "dispatch")],
)
async def test_a_failed_pulse_source_leaves_only_the_units_it_feeds_without_activity_data(
    stores, source, kind
):
    stores.fill()
    stores.failing = {source}

    payload = await live.summary()

    flags = {u["kind"]: u["has_activity_data"] for u in payload["running"]}
    assert flags == {
        "session": kind != "session",
        "job": kind != "job",
        "dispatch": kind != "dispatch",
        "automation": False,
    }


@pytest.mark.parametrize("source", ["held", "plans", "projects", "automations", "recent_jobs"])
async def test_a_failure_elsewhere_leaves_activity_data_alone(stores, source):
    stores.fill()
    stores.failing = {source}

    payload = await live.summary()

    flags = {u["kind"]: u["has_activity_data"] for u in payload["running"]}
    assert flags["session"] and flags["job"] and flags["dispatch"]


async def test_at_most_four_sources_are_read_at_once(stores, monkeypatch):
    stores.fill()
    gate = asyncio.Event()
    reading = {"now": 0, "peak": 0, "started": 0}
    held_open = [
        (live.sessions, "events_since"),
        (live.jobs, "event_times_since"),
        (dispatch_store, "steps_since"),
        (live.automations, "running_runs"),
        (live.record, "pending_held"),
        (live.record, "confirmations_pending"),
        (live.projects, "list_projects"),
        (live.plans, "list_plans"),
        (board_store, "finished_since"),
        (live.automations, "finished_runs"),
        (live.sessions, "ended_since"),
        (dispatch_store, "finished_since"),
    ]

    def waits_for_gate(read):
        async def wrapper(*args, **kwargs):
            reading["now"] += 1
            reading["started"] += 1
            reading["peak"] = max(reading["peak"], reading["now"])
            try:
                await gate.wait()
            finally:
                reading["now"] -= 1
            return await read(*args, **kwargs)

        return wrapper

    for owner, name in held_open:
        monkeypatch.setattr(owner, name, waits_for_gate(getattr(owner, name)))

    task = asyncio.create_task(live.summary())
    await asyncio.sleep(0.05)
    blocked_at = reading["now"]
    gate.set()
    payload = await task

    assert blocked_at == 4
    assert reading["peak"] == 4
    assert reading["started"] == len(held_open)
    assert payload["degraded"] == []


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

    assert sorted(payload["degraded"]) == sorted(s for s in SOURCES if s != "dispatch_steps")
    assert payload["needs_you"] == []
    assert payload["running"] == []
    assert payload["projects"] == []
    assert payload["maps"] == []
    assert payload["recent"] == []
    assert payload["paused_sessions"] == 0
    assert payload["last_event_at"] is None
    assert datetime.fromisoformat(payload["now"]).tzinfo is not None


@pytest.mark.parametrize("source", [s for s in SOURCES if s != "recent"])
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


def recent_by_id(payload: dict) -> dict[str, dict]:
    return {e["id"]: e for e in payload["recent"]}


async def test_every_recent_source_is_read_for_the_last_24_hours(stores):
    await live.summary()

    assert stores.recent_hours == {"jobs": 24, "runs": 24, "sessions": 24, "dispatch": 24}


async def test_a_cards_name_reaches_its_running_and_its_finished_session(stores):
    card = {"id": "item:invented", "title": "Upload queue", "stage": "doing"}
    running = session("sess-named") | {"card": card | {"short": "Photos are backed up"}}
    stores.command = stores.command | {"sessions": [running]}
    stores.ended_sessions = [
        ended_session("sess-done", 100, card_title="Lease fix") | {"card_short": "Network is back"}
    ]

    payload = await live.summary()

    assert by_id(payload["running"])["sess-named"]["short"] == "Photos are backed up"
    assert recent_by_id(payload)["sess-done"]["short"] == "Network is back"


async def test_finished_jobs_become_recent_entries_with_their_outcome(stores):
    ids = [str(uuid.uuid4()) for _ in range(3)]
    stores.finished_jobs = [
        finished_job(ids[0], "succeeded", 100, "Built it"),
        finished_job(ids[1], "failed", 200, "Broke it"),
        finished_job(ids[2], "timed_out", 300, "Ran long"),
    ]

    payload = await live.summary()

    entries = recent_by_id(payload)
    assert {i: entries[i]["outcome"] for i in ids} == {
        ids[0]: "done",
        ids[1]: "failed",
        ids[2]: "timed_out",
    }
    built = entries[ids[0]]
    assert built["kind"] == "job"
    assert built["title"] == "Built it"
    assert built["project"] is None
    assert datetime.fromisoformat(built["finished_at"]) == stores.finished_jobs[0]["finished_at"]


async def test_finished_automation_runs_become_recent_entries(stores):
    stores.finished_runs = [
        finished_run("run-ok", "Nightly sync", "success", 100),
        finished_run("run-bad", "Weekly digest", "error", 200),
    ]

    payload = await live.summary()

    entries = recent_by_id(payload)
    assert entries["run-ok"]["kind"] == "automation"
    assert entries["run-ok"]["title"] == "Nightly sync"
    assert entries["run-ok"]["outcome"] == "done"
    assert entries["run-bad"]["outcome"] == "failed"
    assert entries["run-ok"]["project"] is None


async def test_automation_runs_that_were_skipped_or_missed_are_not_recent_outcomes(stores):
    stores.finished_runs = [
        finished_run("run-skip", "Nothing to say", "skipped", 100),
        finished_run("run-miss", "Late slot", "missed", 200),
        finished_run("run-ok", "Nightly sync", "success", 300),
    ]

    payload = await live.summary()

    assert list(recent_by_id(payload)) == ["run-ok"]


async def test_sessions_that_ended_become_done_recent_entries(stores):
    stores.ended_sessions = [ended_session("gone-1", 100)]

    payload = await live.summary()

    entry = recent_by_id(payload)["gone-1"]
    assert entry["kind"] == "session"
    assert entry["outcome"] == "done"
    assert "sazed" in entry["title"]
    assert "feature/live" in entry["title"]
    assert entry["finished_at"] == stores.ended_sessions[0]["ended_at"].isoformat()
    assert entry["project"] is None


async def test_an_ended_session_is_named_by_its_card_and_left_out_with_no_name(stores):
    stores.ended_sessions = [
        ended_session("carded", 100, repo=None, branch=None, card_title="Live board feed"),
        ended_session("nameless", 90, repo=None, branch=None),
        ended_session("repo-only", 80, branch=None),
    ]

    titles = {i: r["title"] for i, r in recent_by_id(await live.summary()).items()}

    assert titles == {"carded": "Live board feed", "repo-only": "sazed"}


async def test_ended_sessions_do_not_enter_running_or_the_pulse_reads(stores):
    stores.ended_sessions = [ended_session("gone-1", 100)]

    payload = await live.summary()

    assert payload["running"] == []
    assert stores.events_since_calls[0][0] == []


async def test_finished_dispatch_tasks_become_recent_entries_named_like_the_running_unit(stores):
    stores.finished_dispatch = [
        finished_task("plan-a", "ok", "succeeded", 100, project="board"),
        finished_task("plan-a", "bad", "failed", 200),
        finished_task("plan-a", "slow", "timed_out", 300),
    ]

    payload = await live.summary()

    entries = recent_by_id(payload)
    outcomes = {i: e["outcome"] for i, e in entries.items()}
    assert outcomes == {
        "plan-a:ok": "done",
        "plan-a:bad": "failed",
        "plan-a:slow": "timed_out",
    }
    assert entries["plan-a:ok"]["kind"] == "dispatch"
    assert entries["plan-a:ok"]["title"] == "ok: do it"
    assert entries["plan-a:ok"]["project"] == "board"
    assert entries["plan-a:bad"]["project"] is None


async def test_cancelled_jobs_and_dispatch_tasks_never_appear_in_recent(stores):
    cancelled_job = str(uuid.uuid4())
    ok_job = str(uuid.uuid4())
    stores.finished_jobs = [
        finished_job(cancelled_job, "cancelled", 100),
        finished_job(ok_job, "succeeded", 200),
    ]
    stores.finished_dispatch = [
        finished_task("plan-a", "stopped", "cancelled", 100),
        finished_task("plan-a", "ok", "succeeded", 200),
    ]

    payload = await live.summary()

    assert sorted(recent_by_id(payload)) == sorted([ok_job, "plan-a:ok"])
    assert "cancelled" not in {e["outcome"] for e in payload["recent"]}


async def test_dispatch_tasks_that_were_skipped_are_not_recent_outcomes(stores):
    stores.finished_dispatch = [
        finished_task("plan-a", "blocked", "skipped", 100),
        finished_task("plan-a", "ok", "succeeded", 200),
    ]

    payload = await live.summary()

    assert list(recent_by_id(payload)) == ["plan-a:ok"]


async def test_recent_merges_every_source_newest_first_and_stops_at_eight(stores):
    stores.finished_jobs = [finished_job(str(uuid.uuid4()), "succeeded", 100 * n) for n in (3, 7)]
    stores.finished_runs = [finished_run(f"run-{n}", "Sync", "success", 100 * n) for n in (1, 5, 9)]
    stores.ended_sessions = [ended_session(f"gone-{n}", 100 * n) for n in (2, 8)]
    stores.finished_dispatch = [finished_task("plan-a", f"t{n}", "failed", 100 * n) for n in (4, 6)]

    payload = await live.summary()

    ages = [datetime.fromisoformat(e["finished_at"]) for e in payload["recent"]]
    assert len(ages) == 8
    assert ages == sorted(ages, reverse=True)
    assert [e["id"] for e in payload["recent"]][:2] == ["run-1", "gone-2"]
    assert "run-9" not in recent_by_id(payload)


async def test_a_unit_that_finished_a_day_ago_is_not_recent(stores):
    stores.finished_runs = [
        finished_run("run-old", "Sync", "success", 25 * 3600),
        finished_run("run-new", "Sync", "success", 3600),
    ]

    payload = await live.summary()

    assert list(recent_by_id(payload)) == ["run-new"]


@pytest.mark.parametrize("failing", RECENT_SOURCES)
async def test_one_failing_recent_read_names_recent_and_keeps_the_other_three(stores, failing):
    stores.fill()
    stores.failing = {failing}

    payload = await live.summary()

    assert payload["degraded"] == ["recent"]
    kinds_left = {e["kind"] for e in payload["recent"]}
    lost = {
        "recent_jobs": "job",
        "recent_runs": "automation",
        "recent_sessions": "session",
        "recent_dispatch": "dispatch",
    }[failing]
    assert kinds_left == {"job", "automation", "session", "dispatch"} - {lost}
    assert "question" in kinds(payload)


@pytest.mark.parametrize("failing", RECENT_SOURCES)
async def test_one_failing_recent_read_logs_one_warning_naming_recent(stores, caplog, failing):
    stores.fill()
    stores.failing = {failing}

    with caplog.at_level(logging.WARNING):
        await live.summary()

    named = [
        r for r in caplog.records if r.levelno == logging.WARNING and "recent" in r.getMessage()
    ]
    assert len(named) == 1


async def test_a_failing_recent_read_does_not_touch_running_or_needs(stores):
    stores.fill()
    healthy = await live.summary()
    stores.failing = set(RECENT_SOURCES)

    payload = await live.summary()

    assert payload["recent"] == []
    assert [u["id"] for u in payload["running"]] == [u["id"] for u in healthy["running"]]
    assert kinds(payload) == kinds(healthy)


async def test_idle_sessions_are_counted_as_paused_and_leave_running(stores):
    stores.command["sessions"] = [
        session("busy-1"),
        session("idle-1", state="idle"),
        session("idle-2", state="idle"),
    ]

    payload = await live.summary()

    assert [u["id"] for u in payload["running"]] == ["busy-1"]
    assert payload["paused_sessions"] == 2


async def test_pulse_end_is_a_25_second_boundary_just_after_now(stores):
    payload = await live.summary()

    now = datetime.fromisoformat(payload["now"])
    end = datetime.fromisoformat(payload["pulse_end"])
    assert end.tzinfo is not None
    assert end.timestamp() % 25 == 0
    assert now <= end < now + timedelta(seconds=25)


async def test_last_event_at_is_the_newest_event_the_pulses_read(stores):
    now = clock.now()
    stores.command["sessions"] = [session("live-1")]
    stores.command["sessions"][0]["last_heard_at"] = now - timedelta(seconds=300)
    stores.session_events = [{"session_id": "live-1", "ts": now.timestamp() - 12}]

    payload = await live.summary()

    assert datetime.fromisoformat(payload["last_event_at"]).timestamp() == pytest.approx(
        now.timestamp() - 12, abs=0.001
    )


async def test_last_event_at_is_null_when_nothing_is_running(stores):
    stores.ended_sessions = [ended_session("gone-1", 30)]

    payload = await live.summary()

    assert payload["last_event_at"] is None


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
