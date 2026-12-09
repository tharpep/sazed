"""app/record/store.py's real open_row and close_row against change_record (migration 050)."""

import json
import uuid

import pytest

from app.abilities import classification
from app.agent.context import ToolContext
from app.record import store

pytestmark = pytest.mark.real_record

SESSION = uuid.UUID("dddddddd-dddd-dddd-dddd-dddddddddddd")
CHAT = ToolContext(
    actor="chat", session_id=str(SESSION), run_id="run-1", interactive=True, approval="appr-1"
)


async def _row(pool, row_id: int):
    return await pool.fetchrow("SELECT * FROM change_record WHERE id = $1", row_id)


async def test_open_row_inserts_a_checked_row(pool):
    row_id = await store.open_row(
        CHAT, "create_task", {"title": "Lunch"}, classification("create_task")
    )

    row = await _row(pool, row_id)
    assert (row["actor"], row["tool"], row["status"]) == ("chat", "create_task", "checked")
    assert row["session_id"] == SESSION
    assert (row["run_id"], row["interactive"], row["approval_id"]) == ("run-1", True, "appr-1")
    assert json.loads(row["args"]) == {"title": "Lunch"}
    assert (row["ability"], row["class"], row["outward"]) == ("tasks", "self", False)
    assert row["tainted"] is False
    assert row["finished_at"] is None


async def test_close_row_sets_the_outcome_and_the_finish_time(pool):
    row_id = await store.open_row(CHAT, "create_task", {}, None)

    await store.close_row(row_id, "done", "created")

    row = await _row(pool, row_id)
    assert (row["status"], row["result_summary"]) == ("done", "created")
    assert row["finished_at"] is not None


async def test_close_row_marks_a_failure(pool):
    row_id = await store.open_row(CHAT, "create_task", {}, None)

    await store.close_row(row_id, "failed", None)

    row = await _row(pool, row_id)
    assert (row["status"], row["result_summary"]) == ("failed", None)


async def test_close_row_cuts_the_summary_to_its_limit(pool):
    row_id = await store.open_row(CHAT, "create_task", {}, None)

    await store.close_row(row_id, "done", "x" * (store.SUMMARY_CHARS + 200))

    assert len((await _row(pool, row_id))["result_summary"]) == store.SUMMARY_CHARS


async def test_a_nul_escape_in_the_arguments_does_not_stop_the_insert(pool):
    row_id = await store.open_row(CHAT, "create_task", {"text": "a\x00b"}, None)

    assert json.loads((await _row(pool, row_id))["args"]) == {"text": "ab"}


async def test_a_row_for_a_run_with_no_session_is_stored(pool):
    ctx = ToolContext(actor="automation", session_id=None, run_id="run-2", interactive=False)

    row_id = await store.open_row(ctx, "send_email", {}, None)

    row = await _row(pool, row_id)
    assert (row["actor"], row["session_id"], row["interactive"]) == ("automation", None, False)
