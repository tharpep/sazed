"""`open` and `computers` on GET /board/live, and what a closed report adds to `recent`."""

from datetime import datetime, timedelta

import pytest

from app.board import live
from tests.open_rows import ago, helper, report
from tests.test_board_live import NOW, assemble, command, session
from tests.test_board_live_summary import JOB_A, JOB_B, Stores, clock, ended_session
from tests.test_board_live_summary import job as live_job
from tests.test_board_live_summary import session as live_session

NEW_KEYS = {"open", "computers"}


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
