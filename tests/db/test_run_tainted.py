"""store.run_tainted and the tainted column against change_record on Postgres (card c0209fa4)."""

import uuid

import pytest

from app.abilities import classification
from app.agent.context import ToolContext
from app.policy import Decision
from app.record import store

pytestmark = pytest.mark.real_record

SESSION = uuid.UUID("dddddddd-dddd-dddd-dddd-dddddddddddd")
ALLOW = Decision("allow")
PAUSE = Decision("pause", "fetch_url sends data out and this run read outside content")


OTHER_SESSION = uuid.UUID("eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee")


def _ctx(run_id: str = "run-1", tainted: bool = False, session=SESSION) -> ToolContext:
    session_id = None if session is None else str(session)
    return ToolContext("think", session_id, run_id, False, tainted=tainted)


async def _ran(
    pool,
    tool: str,
    run_id: str = "run-1",
    status: str = "done",
    session=SESSION,
    hours_ago: float = 0,
) -> None:
    ctx = _ctx(run_id, session=session)
    row_id = await store.open_row(ctx, tool, {}, classification(tool), ALLOW)
    await store.close_row(row_id, "failed" if status == "failed" else "done", None)
    if status not in ("done", "failed"):
        await pool.execute("UPDATE change_record SET status = $2 WHERE id = $1", row_id, status)
    await pool.execute(
        "UPDATE change_record SET at = now() - make_interval(secs => $2::float8 * 3600)"
        " WHERE id = $1",
        row_id,
        float(hours_ago),
    )


@pytest.mark.parametrize("session", [SESSION, None])
@pytest.mark.parametrize("status", ["done", "failed", "checked"])
async def test_a_taints_row_that_ran_taints_its_run(pool, status, session):
    await _ran(pool, "get_email", status=status, session=session)

    assert await store.run_tainted("run-1", None if session is None else str(session)) is True


@pytest.mark.parametrize("status", ["held", "denied", "expired"])
async def test_a_taints_row_that_never_ran_does_not_taint(pool, status):
    await _ran(pool, "get_email", status=status)

    assert await store.run_tainted("run-1", str(SESSION)) is False


@pytest.mark.parametrize("status", ["held", "denied", "expired"])
async def test_a_taints_row_that_never_ran_in_an_earlier_run_does_not_taint(pool, status):
    await _ran(pool, "get_email", run_id="run-0", status=status, hours_ago=1)
    await _ran(pool, "create_event", run_id="run-1")

    assert await store.run_tainted("run-1", str(SESSION)) is False


async def test_a_row_for_a_tool_that_does_not_taint_does_not_taint(pool):
    await _ran(pool, "create_event")

    assert await store.run_tainted("run-1", str(SESSION)) is False


async def test_a_run_with_no_rows_is_untainted(pool):
    assert await store.run_tainted("run-1", str(SESSION)) is False


@pytest.mark.parametrize(
    ("tainting", "expected"),
    [("recent", True), ("middle", True), ("oldest", False)],
)
async def test_the_two_most_recent_other_runs_of_the_session_count(pool, tainting, expected):
    hours = {"recent": 1, "middle": 2, "oldest": 3}
    for run, ago in hours.items():
        tool = "get_email" if run == tainting else "create_event"
        await _ran(pool, tool, run_id=run, hours_ago=ago)

    assert await store.run_tainted("current", str(SESSION)) is expected


async def test_the_current_run_counts_when_it_has_rows_and_others_do_too(pool):
    await _ran(pool, "get_email", run_id="current")
    for run, ago in (("a", 1), ("b", 2), ("c", 3)):
        await _ran(pool, "create_event", run_id=run, hours_ago=ago)

    assert await store.run_tainted("current", str(SESSION)) is True


async def test_a_late_row_does_not_bring_an_old_run_back_into_the_window(pool):
    await _ran(pool, "create_event", run_id="x", hours_ago=5)
    await _ran(pool, "create_event", run_id="x", hours_ago=0.2)
    await _ran(pool, "create_event", run_id="y", hours_ago=0.5)
    await _ran(pool, "get_email", run_id="z", hours_ago=1)

    assert await store.run_tainted("current", str(SESSION)) is True


async def test_a_run_that_started_before_the_two_latest_does_not_count(pool):
    await _ran(pool, "create_event", run_id="x", hours_ago=0.2)
    await _ran(pool, "create_event", run_id="y", hours_ago=1)
    await _ran(pool, "get_email", run_id="z", hours_ago=2)
    await _ran(pool, "create_event", run_id="z", hours_ago=3)

    assert await store.run_tainted("current", str(SESSION)) is False


async def test_a_taints_row_of_another_session_does_not_taint(pool):
    await _ran(pool, "get_email", run_id="run-2", session=OTHER_SESSION, hours_ago=1)

    assert await store.run_tainted("run-1", str(SESSION)) is False
    assert await store.run_tainted("run-2", str(OTHER_SESSION)) is True


async def test_with_no_session_only_the_current_run_counts(pool):
    await _ran(pool, "get_email", run_id="run-0", session=None, hours_ago=1)
    await _ran(pool, "get_email", run_id="run-2", hours_ago=1)

    assert await store.run_tainted("run-1", None) is False
    assert await store.run_tainted("run-0", None) is True


async def test_a_held_taints_call_does_not_taint(pool):
    await store.hold(_ctx(), "ingest_url", {"url": "https://example.com"}, None, PAUSE)

    assert await store.run_tainted("run-1", str(SESSION)) is False


async def test_open_row_writes_tainted_true(pool):
    row_id = await store.open_row(_ctx(tainted=True), "fetch_url", {}, None, ALLOW)

    row = await pool.fetchrow("SELECT tainted FROM change_record WHERE id = $1", row_id)
    assert row["tainted"] is True


async def test_hold_writes_tainted_true_to_the_row_and_the_payload(pool):
    approval_id = (await store.hold(_ctx(tainted=True), "fetch_url", {}, None, PAUSE)).approval_id

    row = await pool.fetchrow(
        "SELECT tainted FROM change_record WHERE approval_id = $1", approval_id
    )
    payload = await pool.fetchval(
        "SELECT payload->>'tainted' FROM approvals WHERE id = $1", uuid.UUID(approval_id)
    )
    assert (row["tainted"], payload) == (True, "true")
