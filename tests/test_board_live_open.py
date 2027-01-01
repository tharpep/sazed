"""`open` and `computers` on GET /board/live, and what a closed report adds to `recent`."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi.encoders import jsonable_encoder

from app.board import dispatch, live
from app.jobs import store as jobs
from app.sessions import store as sessions
from tests.open_rows import ago, helper, report
from tests.test_board_live import NOW, assemble, command, session
from tests.test_board_live_summary import JOB_A, JOB_B, Stores, clock, ended_session
from tests.test_board_live_summary import job as live_job
from tests.test_board_live_summary import session as live_session
from tests.waits_world import World

NEW_KEYS = {"open", "computers"}
RECENT_SESSIONS = sessions.recent


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> Stores:
    return Stores(monkeypatch)


def reported(session_id="s1", **fields) -> dict:
    return report(session_id, now=clock.now(), **fields)


def before(seconds: float) -> datetime:
    return clock.now() - timedelta(seconds=seconds)


def open_ids(payload) -> list[str]:
    return [u["id"] for u in payload["open"]]


def recent(payload) -> list[tuple[str, str, datetime]]:
    return [
        (e["id"], e["title"], datetime.fromisoformat(e["finished_at"])) for e in payload["recent"]
    ]


def test_assemble_without_the_new_inputs_lists_hook_sessions_and_no_computers():
    payload = assemble(command=command(sessions=[session()]))

    assert payload["computers"] == []
    assert [(u["id"], u["computer"]) for u in payload["open"]] == [("sess-1", None)]


def test_reports_leave_todays_keys_alone_and_computers_come_newest_first():
    cmd = command(sessions=[session()])
    plain = assemble(command=cmd)

    payload = assemble(
        command=cmd,
        reports=[report("sess-1", status="idle", now=NOW)],
        computers=[
            {"name": "Laptop", "heard_at": ago(40, NOW)},
            {"name": "PC", "heard_at": ago(5, NOW)},
        ],
    )

    assert {k: v for k, v in payload.items() if k not in NEW_KEYS} == {
        k: v for k, v in plain.items() if k not in NEW_KEYS
    }
    assert [(u["id"], u["state"]) for u in payload["open"]] == [("sess-1", "your_turn")]
    assert payload["computers"] == [
        {"name": "PC", "heard_at": ago(5, NOW).isoformat()},
        {"name": "Laptop", "heard_at": ago(40, NOW).isoformat()},
    ]


def one_of_each(stores: Stores) -> None:
    """A hook session the PC reports idle, with a helper going, so each new read shows."""
    stores.command["sessions"] = [live_session("s1")]
    stores.reports = [reported(status="idle")]
    stores.helper_rows = [helper(session_id="s1", now=clock.now())]
    stores.computers = [{"name": "PC", "heard_at": before(5)}]


async def test_summary_reads_the_reports_their_helpers_and_the_computers(stores):
    one_of_each(stores)
    stores.reports.append(reported("s2", name="Recipe app handoff"))

    payload = await live.summary()

    assert payload["degraded"] == []
    rows = {u["id"]: (u["state"], u["computer"], len(u["helpers"])) for u in payload["open"]}
    assert rows == {"s1": ("working", "PC", 1), "s2": ("working", "PC", 0)}
    assert payload["computers"] == [{"name": "PC", "heard_at": before(5).isoformat()}]
    assert stores.report_hours == [24]
    [(ids, since)] = stores.helper_calls
    assert {"s1", "s2"} <= set(ids)
    assert since == pytest.approx(before(30 * 60).timestamp(), abs=1)


@pytest.mark.parametrize(
    ("failing", "degraded", "computer", "helpers", "computers"),
    [
        ("open_sessions", "open_sessions", None, 1, 1),
        ("computers", "open_sessions", "PC", 1, 0),
        ("helpers", "helpers", "PC", 0, 1),
    ],
)
async def test_each_new_read_degrades_alone(
    stores, failing, degraded, computer, helpers, computers
):
    one_of_each(stores)
    stores.failing = {failing}

    payload = await live.summary()

    assert payload["degraded"] == [degraded]
    (row,) = payload["open"]
    assert (row["computer"], len(row["helpers"])) == (computer, helpers)
    assert len(payload["computers"]) == computers


async def test_a_session_that_ended_after_its_report_is_not_open_even_with_no_name(stores):
    stores.reports = [reported(heard=5)]
    stores.ended_sessions = [ended_session("s1", 2, repo=None, branch=None)]

    payload = await live.summary()

    assert open_ids(payload) == []


async def test_a_resumed_session_is_open_and_not_recent(stores):
    stores.reports = [reported(heard=5)]
    stores.ended_sessions = [ended_session("s1", 300)]

    payload = await live.summary()

    assert open_ids(payload) == ["s1"]
    assert payload["recent"] == []


async def test_a_closed_report_with_later_hooks_is_open_and_not_recent(stores):
    stores.command["sessions"] = [live_session("s1")]
    stores.reports = [reported(is_open=False, heard=600)]

    payload = await live.summary()

    assert open_ids(payload) == ["s1"]
    assert payload["recent"] == []


async def test_a_closed_report_with_hooks_before_the_computers_last_frame_is_open(stores):
    stores.command["sessions"] = [live_session("s1") | {"last_heard_at": before(100)}]
    stores.reports = [reported(is_open=False, heard=600, device=5)]

    payload = await live.summary()

    assert open_ids(payload) == ["s1"]
    assert payload["recent"] == []


async def test_a_nameless_hook_session_listed_just_after_its_end_is_recent_not_open(stores):
    stores.reports = [reported(heard=5)]
    stores.ended_sessions = [ended_session("s1", 35, repo=None, branch=None)]

    payload = await live.summary()

    assert open_ids(payload) == []
    assert recent(payload) == [("s1", "Trail map runner setup", before(35))]


@pytest.mark.parametrize(
    ("report_fields", "ended"),
    [
        pytest.param({"heard": 5}, 2, id="before-the-next-frame"),
        pytest.param({"heard": 5}, 35, id="listed-30s-after-the-end"),
        pytest.param({"heard": 600, "is_open": False}, 590, id="after-the-report-closed"),
    ],
)
async def test_an_ended_session_is_recent_once_at_its_end_under_the_reports_name(
    stores, report_fields, ended
):
    stores.reports = [reported(**report_fields)]
    stores.ended_sessions = [ended_session("s1", ended)]

    payload = await live.summary()

    assert open_ids(payload) == []
    assert recent(payload) == [("s1", "Trail map runner setup", before(ended))]


async def test_a_closed_report_joins_recent_as_done_when_it_was_last_listed(stores):
    stores.reports = [reported(name="Recipe app handoff", is_open=False, heard=120, device=5)]

    payload = await live.summary()

    assert open_ids(payload) == []
    assert payload["recent"] == [
        {
            "kind": "session",
            "id": "s1",
            "title": "Recipe app handoff",
            "outcome": "done",
            "finished_at": before(120).isoformat(),
            "project": None,
            "card": None,
            "pr": None,
            "result": None,
        }
    ]


CARD = {"id": "item:c1", "title": "Draw the trail map", "stage": "doing"}


@pytest.mark.parametrize(
    ("hooked", "title"),
    [
        pytest.param({}, "sazed main", id="repo"),
        pytest.param({"card": CARD}, "Draw the trail map", id="card"),
        pytest.param(None, None, id="nothing-to-call-it"),
    ],
)
async def test_a_nameless_closed_report_is_recent_only_with_a_card_or_a_repo(stores, hooked, title):
    if hooked is not None:
        view = live_session("s1") | {"last_heard_at": before(600)} | hooked
        stores.command["sessions"] = [view]
    stores.reports = [reported(name=None, is_open=False, heard=120, device=5)]

    payload = await live.summary()

    assert [e["title"] for e in payload["recent"]] == ([title] if title else [])


async def test_a_jobs_last_step_is_its_newest_event_however_old_else_its_start(stores):
    stores.command["working"] = [
        live_job(JOB_A, "Job A") | {"elapsed_s": 3600},
        live_job(JOB_B, "Job B") | {"elapsed_s": 1800},
    ]
    stores.job_events = {JOB_A: [{"at": before(1200)}, {"at": before(900)}]}

    payload = await live.summary()

    rows = {u["id"]: (u["last_step_at"], u["pulse"]) for u in payload["open"]}
    assert rows == {
        JOB_A: (before(900).isoformat(), [0] * 12),
        JOB_B: (before(1800).isoformat(), [0] * 12),
    }
    [ids] = stores.last_event_calls
    assert sorted(map(str, ids)) == sorted([JOB_A, JOB_B])
    assert payload["degraded"] == []


async def test_a_failed_last_event_read_is_named_job_events(stores):
    stores.command["working"] = [live_job(JOB_A, "Job A")]
    stores.failing = {"last_event_times"}

    payload = await live.summary()

    assert payload["degraded"] == ["job_events"]
    assert open_ids(payload) == [JOB_A]


class Board(World):
    """The real `live.summary()` and Home summary over a pool holding sessions and jobs."""

    def __init__(self, monkeypatch) -> None:
        super().__init__(monkeypatch)
        self.sessions: list[dict] = []
        self.step_reads: list[tuple] = []
        self.steps_down = False
        monkeypatch.setattr(sessions, "recent", RECENT_SESSIONS)
        monkeypatch.setattr(sessions, "events_since", AsyncMock(return_value=[]))
        monkeypatch.setattr(sessions, "helpers", AsyncMock(return_value=[]))

    async def fetch(self, sql, *args):
        words = " ".join(sql.split())
        if "FROM agent_session_events" in words:
            self.step_reads.append(args)
            if self.steps_down:
                raise RuntimeError("the steps are down")
            return []
        if words.startswith("SELECT") and "FROM agent_sessions" in words:
            if "last_heard_at" in words and "JOIN" not in words:
                return [dict(s) for s in self.sessions]
        return await super().fetch(sql, *args)

    def session(self, session_id, plan=None, *, state="running") -> None:
        now = datetime.now(UTC)
        empty = (
            "card_id role ended_at doing doing_source doing_ts doing_seq question "
            "question_agent question_ts question_seq cleared_ts cleared_seq"
        )
        self.sessions.append(
            dict.fromkeys(empty.split())
            | {
                "session_id": session_id,
                "host": "desk",
                "cwd": "/work/garden",
                "repo": "garden",
                "branch": "feature/walk",
                "started_at": now - timedelta(minutes=5),
                "working_since": now - timedelta(minutes=5),
                "last_heard_at": now,
                "state": state,
                "state_ts": now.timestamp(),
                "state_seq": 0,
                "plan": None if plan is None else json.dumps(plan),
                "plan_ts": None if plan is None else now.timestamp(),
                "plan_seq": None if plan is None else 0,
            }
        )


@pytest.fixture
def board(monkeypatch) -> Board:
    return Board(monkeypatch)


def part(title, status, began_at=None) -> dict:
    return {"title": title, "status": status, "began_at": began_at}


async def open_rows() -> dict[str, dict]:
    payload = jsonable_encoder(await live.summary())
    assert payload["degraded"] == []
    return {u["id"]: u for u in payload["open"]}


def seconds(value: str | None) -> float | None:
    return None if value is None else datetime.fromisoformat(value).timestamp()


@pytest.mark.parametrize("state", ["running", "idle"])
async def test_a_session_with_an_unfinished_plan_carries_its_parts(board, state):
    began = datetime.now(UTC).timestamp() - 90
    plan = [
        part("Dig", "completed", began),
        part("Plant", "in_progress", began + 30),
        part("Water", "pending"),
    ]
    board.session("s1", plan, state=state)

    row = (await open_rows())["s1"]

    assert [set(p) for p in row["plan"]] == [{"title", "status", "began_at"}] * 3
    assert [(p["title"], p["status"], seconds(p["began_at"])) for p in row["plan"]] == [
        ("Dig", "completed", pytest.approx(began)),
        ("Plant", "in_progress", pytest.approx(began + 30)),
        ("Water", "pending", None),
    ]


@pytest.mark.parametrize(
    "plan",
    [
        pytest.param([part("Dig", "completed"), part("Plant", "completed")], id="all-completed"),
        pytest.param([], id="cleared"),
        pytest.param(None, id="never-planned"),
    ],
)
async def test_a_session_with_nothing_left_to_do_has_no_plan_on_its_live_row(board, plan):
    board.session("s1", plan)

    row = (await open_rows())["s1"]

    assert (row["plan"], row["trail"]) == (None, None)


async def test_a_session_its_computer_speaks_for_keeps_the_plan_its_hooks_sent(board, monkeypatch):
    board.session("s1", [part("Dig", "pending")])
    now = datetime.now(UTC)
    reports = [report("s1", now=now), report("s2", now=now)]
    monkeypatch.setattr(sessions, "open_reports", AsyncMock(return_value=reports))

    rows = await open_rows()

    assert (rows["s1"]["computer"], [p["title"] for p in rows["s1"]["plan"]]) == ("PC", ["Dig"])
    assert (rows["s2"]["plan"], rows["s2"]["trail"]) == (None, None)


async def test_dispatch_and_automation_rows_have_no_plan_and_no_trail(board, monkeypatch):
    now = datetime.now(UTC)
    plan = {"plan": "plan-a", "project": None, "repo": None, "tasks": [{"id": "t1"}]}
    row = {"plan": "plan-a", "task": "t1", "state": "running", "line": "Digging", "meta": {}}
    rows = [row | {"ts": now.timestamp() - 60, "received_at": now}]
    for name, value in (
        ("plan_rows", [plan]),
        ("rows_for", rows),
        ("steps_since", {}),
        ("heartbeats", {}),
        ("finished_since", []),
    ):
        monkeypatch.setattr(dispatch, name, AsyncMock(return_value=value))
    run = {"id": "run-1", "name": "Nightly sync", "started_at": now}
    monkeypatch.setattr(live.automations, "running_runs", AsyncMock(return_value=[run]))

    found = await open_rows()

    assert {u["kind"]: (u["plan"], u["trail"]) for u in found.values()} == {
        "dispatch": (None, None),
        "automation": (None, None),
    }


def claude_step(name: str) -> dict:
    block = {"type": "tool_use", "name": name, "input": {"file_path": "notes.txt"}}
    event = {"type": "assistant", "message": {"content": [block]}}
    return {"at": datetime.now(UTC), "event": event}


def agy_step(name: str, index: int, state: str) -> dict:
    update = {
        "step_type": "tool",
        "step_index": index,
        "state": state,
        "tool_info": {"name": name, "parameters": {"query": "soil"}},
    }
    return {"at": datetime.now(UTC), "event": {"step_update": update}}


async def test_a_jobs_trail_is_its_timeline_grouped_by_tool(board, monkeypatch):
    unit = board.loose_job("sweep", status="running")
    events = [
        claude_step("Read"),
        claude_step("Read"),
        {"at": datetime.now(UTC), "event": {"type": "system"}},
        claude_step("Bash"),
        agy_step("search_web", 2, "ACTIVE"),
        agy_step("search_web", 2, "DONE"),
        claude_step("Read"),
    ]
    monkeypatch.setattr(jobs, "get_recent_events", AsyncMock(return_value=events))

    row = (await open_rows())[unit.removeprefix("job:")]

    assert row["trail"] == [
        ["Read", 2, 0],
        ["Bash", 1, 0],
        ["search_web", 1, 0],
        ["Read", 1, 0],
    ]
    assert row["plan"] is None


async def test_a_job_with_no_step_has_no_trail(board):
    unit = board.loose_job("sweep", status="running")

    row = (await open_rows())[unit.removeprefix("job:")]

    assert (row["plan"], row["trail"]) == (None, None)


async def test_the_sessions_trails_are_read_once_for_all_of_them(board):
    for session_id in ("s1", "s2", "s3"):
        board.session(session_id)

    rows = await open_rows()

    assert [rows[s]["trail"] for s in ("s1", "s2", "s3")] == [None, None, None]
    [args] = board.step_reads
    assert any(isinstance(a, list) and {"s1", "s2", "s3"} <= set(a) for a in args)


async def test_a_failed_trail_read_leaves_the_trail_null_and_is_named_degraded(board):
    board.session("s1", [part("Dig", "pending")])
    board.steps_down = True

    payload = jsonable_encoder(await live.summary())

    [row] = payload["open"]
    assert row["trail"] is None
    assert [p["title"] for p in row["plan"]] == ["Dig"]
    assert row["pulse"] is not None
    assert payload["degraded"] == ["trails"]


async def test_the_trail_of_a_closed_report_is_not_read(board, monkeypatch):
    now = datetime.now(UTC)
    reports = [report("s1", now=now), report("s2", now=now) | {"open": False}]
    monkeypatch.setattr(sessions, "open_reports", AsyncMock(return_value=reports))

    await open_rows()

    assert [args[0] for args in board.step_reads] == [["s1"]]
