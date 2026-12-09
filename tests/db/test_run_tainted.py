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


def _ctx(run_id: str = "run-1", tainted: bool = False) -> ToolContext:
    return ToolContext("think", str(SESSION), run_id, False, tainted=tainted)


async def _ran(pool, tool: str, run_id: str = "run-1", status: str = "done") -> None:
    row_id = await store.open_row(_ctx(run_id), tool, {}, classification(tool), ALLOW)
    await store.close_row(row_id, "failed" if status == "failed" else "done", None)
    if status not in ("done", "failed"):
        await pool.execute("UPDATE change_record SET status = $2 WHERE id = $1", row_id, status)


@pytest.mark.parametrize("status", ["done", "failed", "checked"])
async def test_a_taints_row_that_ran_taints_its_run(pool, status):
    await _ran(pool, "get_email", status=status)

    assert await store.run_tainted("run-1") is True


@pytest.mark.parametrize("status", ["held", "denied", "expired"])
async def test_a_taints_row_that_never_ran_does_not_taint(pool, status):
    await _ran(pool, "get_email", status=status)

    assert await store.run_tainted("run-1") is False


async def test_a_row_for_a_tool_that_does_not_taint_does_not_taint(pool):
    await _ran(pool, "create_event")

    assert await store.run_tainted("run-1") is False


async def test_a_taints_row_of_another_run_does_not_taint(pool):
    await _ran(pool, "get_email", run_id="run-2")

    assert await store.run_tainted("run-1") is False
    assert await store.run_tainted("run-2") is True


async def test_a_run_with_no_rows_is_untainted_and_no_run_is_too(pool):
    assert await store.run_tainted("run-1") is False
    assert await store.run_tainted(None) is False


async def test_a_held_taints_call_does_not_taint(pool):
    await store.hold(_ctx(), "ingest_url", {"url": "https://example.com"}, None, PAUSE)

    assert await store.run_tainted("run-1") is False


async def test_open_row_writes_tainted_true(pool):
    row_id = await store.open_row(_ctx(tainted=True), "fetch_url", {}, None, ALLOW)

    row = await pool.fetchrow("SELECT tainted FROM change_record WHERE id = $1", row_id)
    assert row["tainted"] is True


async def test_hold_writes_tainted_true_to_the_row_and_the_payload(pool):
    approval_id = await store.hold(_ctx(tainted=True), "fetch_url", {}, None, PAUSE)

    row = await pool.fetchrow(
        "SELECT tainted FROM change_record WHERE approval_id = $1", approval_id
    )
    payload = await pool.fetchval(
        "SELECT payload->>'tainted' FROM approvals WHERE id = $1", uuid.UUID(approval_id)
    )
    assert (row["tainted"], payload) == (True, "true")
