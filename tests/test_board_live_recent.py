"""The store reads behind GET /board/live's `recent`: finished automation runs, sessions that
ended and dispatch tasks that reached a final state. Finished jobs come from the existing
`board.store.finished_since`."""

import uuid
from datetime import UTC, datetime, timedelta

from app.automations import store as automations
from app.board import dispatch
from app.sessions import store as sessions

RUN_ID = uuid.UUID("33333333-3333-3333-3333-333333333333")
AT = datetime(2026, 12, 19, 11, 0, tzinfo=UTC)


class _Pool:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.calls = []

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        return self.rows


async def test_finished_runs_reads_finished_automation_runs_for_the_window(monkeypatch):
    pool = _Pool(
        [
            {"id": RUN_ID, "name": "Nightly sync", "status": "success", "finished_at": AT},
            {"id": uuid.uuid4(), "name": "Weekly digest", "status": "error", "finished_at": AT},
        ]
    )
    monkeypatch.setattr(automations, "get_pool", lambda: pool)

    rows = await automations.finished_runs(24)

    [(sql, args)] = pool.calls
    assert args == (24,)
    assert "FROM automation_runs" in sql
    assert "JOIN automations" in sql
    assert "finished_at" in sql
    assert len(rows) == 2


async def test_finished_runs_rows_carry_a_text_id_the_name_the_status_and_the_finish_time(
    monkeypatch,
):
    pool = _Pool([{"id": RUN_ID, "name": "Nightly sync", "status": "success", "finished_at": AT}])
    monkeypatch.setattr(automations, "get_pool", lambda: pool)

    [row] = await automations.finished_runs(24)

    assert row == {
        "id": str(RUN_ID),
        "name": "Nightly sync",
        "status": "success",
        "finished_at": AT,
    }


async def test_ended_since_reads_sessions_that_ended_in_the_window(monkeypatch):
    row = {
        "session_id": "sess-1",
        "repo": "sazed",
        "branch": "feature/live",
        "ended_at": AT,
        "card_title": "Live board feed",
    }
    pool = _Pool([row])
    monkeypatch.setattr(sessions, "get_pool", lambda: pool)

    rows = await sessions.ended_since(24)

    [(sql, args)] = pool.calls
    assert args == (24, ["main", "master"])
    assert "FROM agent_sessions" in sql
    assert "ended_at" in sql
    assert rows == [row]


PLAN = {
    "plan": "ui-pass",
    "project": "board",
    "tasks": [
        {"id": "api", "goal": "Add the endpoints"},
        {"id": "ui", "goal": "Draw the card"},
        {"id": "docs", "goal": "Write it up"},
    ],
}


def _row(task, state, age_s, *, run_state=None, plan="ui-pass"):
    return {
        "plan": plan,
        "task": task,
        "ts": (datetime.now(UTC) - timedelta(seconds=age_s)).timestamp(),
        "state": state,
        "run_state": run_state or state,
    }


async def _finished(monkeypatch, rows, hours=24, plans=(PLAN,), asked=None):
    async def plan_rows():
        return list(plans)

    async def rows_for(plan=None, since=None):
        if asked is not None:
            asked.append(since)
        return [r for r in rows if since is None or r["ts"] >= since.timestamp()]

    monkeypatch.setattr(dispatch, "plan_rows", plan_rows)
    monkeypatch.setattr(dispatch, "rows_for", rows_for)
    return await dispatch.finished_since(hours)


async def test_a_task_whose_latest_row_is_final_is_finished_with_its_run_state(monkeypatch):
    rows = [_row("api", "running", 600), _row("api", "done", 60, run_state="succeeded")]

    [entry] = await _finished(monkeypatch, rows)

    assert set(entry) == {"plan", "task", "title", "state", "finished_at", "project"}
    assert (entry["plan"], entry["task"]) == ("ui-pass", "api")
    assert entry["state"] == "succeeded"
    assert entry["title"] == "api: Add the endpoints"
    assert entry["project"] == "board"
    assert entry["finished_at"] == datetime.fromtimestamp(rows[-1]["ts"], UTC)


async def test_failed_and_timed_out_tasks_are_finished_too(monkeypatch):
    rows = [
        _row("api", "failed", 60),
        _row("ui", "failed", 120, run_state="timed_out"),
    ]

    entries = await _finished(monkeypatch, rows)

    assert {e["task"]: e["state"] for e in entries} == {"api": "failed", "ui": "timed_out"}


async def test_a_cancelled_task_is_not_finished(monkeypatch):
    rows = [
        _row("docs", "cleaned", 180, run_state="cancelled"),
        _row("api", "done", 60, run_state="succeeded"),
    ]

    entries = await _finished(monkeypatch, rows)

    assert [e["task"] for e in entries] == ["api"]


async def test_running_waiting_and_skipped_tasks_are_not_finished(monkeypatch):
    rows = [
        _row("api", "running", 60),
        _row("ui", "waiting", 60, run_state="needs_input"),
        _row("docs", "blocked", 60, run_state="skipped"),
    ]

    assert await _finished(monkeypatch, rows) == []


async def test_a_task_run_again_after_it_finished_is_not_finished(monkeypatch):
    rows = [_row("api", "failed", 600), _row("api", "running", 30)]

    assert await _finished(monkeypatch, rows) == []


async def test_a_task_finished_before_the_window_is_left_out(monkeypatch):
    rows = [_row("api", "done", 25 * 3600, run_state="succeeded"), _row("ui", "failed", 3600)]

    entries = await _finished(monkeypatch, rows, hours=24)

    assert [e["task"] for e in entries] == ["ui"]


async def test_finished_tasks_come_newest_first_one_per_task(monkeypatch):
    rows = [
        _row("api", "failed", 900),
        _row("api", "done", 300, run_state="succeeded"),
        _row("ui", "failed", 60),
        _row("docs", "failed", 600),
    ]

    entries = await _finished(monkeypatch, rows)

    assert [e["task"] for e in entries] == ["ui", "api", "docs"]
    assert entries[1]["state"] == "succeeded"


async def test_a_task_of_an_unknown_plan_is_titled_by_its_task_id_with_no_project(monkeypatch):
    rows = [_row("lost", "failed", 60, plan="gone-plan")]

    [entry] = await _finished(monkeypatch, rows)

    assert entry["title"] == "lost"
    assert entry["project"] is None


async def test_finished_since_asks_for_rows_from_the_start_of_the_window(monkeypatch):
    asked: list[datetime | None] = []

    before = datetime.now(UTC)
    await _finished(monkeypatch, [], hours=24, asked=asked)
    after = datetime.now(UTC)

    [since] = asked
    assert before - timedelta(hours=24) <= since <= after - timedelta(hours=24)


async def test_rows_for_without_a_cutoff_still_returns_every_row_the_pool_gives(monkeypatch):
    pool = _Pool([{"plan": "ui-pass", "task": t, "ts": 1.0, "meta": None} for t in ("a", "b")])
    monkeypatch.setattr(dispatch, "get_pool", lambda: pool)

    rows = await dispatch.rows_for()

    assert [r["task"] for r in rows] == ["a", "b"]


async def test_rows_for_with_a_cutoff_filters_rows_by_ts_at_that_moment(monkeypatch):
    pool = _Pool()
    monkeypatch.setattr(dispatch, "get_pool", lambda: pool)
    cutoff = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)

    await dispatch.rows_for(since=cutoff)

    [(sql, args)] = pool.calls
    assert "r.ts >=" in " ".join(sql.split())
    assert cutoff.timestamp() in args


async def test_rows_for_with_a_cutoff_still_filters_by_plan(monkeypatch):
    pool = _Pool()
    monkeypatch.setattr(dispatch, "get_pool", lambda: pool)
    cutoff = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)

    await dispatch.rows_for("ui-pass", since=cutoff)

    [(_, args)] = pool.calls
    assert "ui-pass" in args
    assert cutoff.timestamp() in args


async def test_rows_for_with_a_cutoff_keeps_the_row_shape(monkeypatch):
    row = {"plan": "ui-pass", "task": "api", "ts": AT.timestamp(), "meta": "{}"}
    pool = _Pool([row])
    monkeypatch.setattr(dispatch, "get_pool", lambda: pool)

    [shaped] = await dispatch.rows_for(since=AT - timedelta(hours=1))

    assert shaped["task"] == "api"
    assert shaped["meta"] == {}
