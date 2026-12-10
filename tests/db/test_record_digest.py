"""The digest's SQL on Postgres: who counts, the release pairing, and the once-only verdict."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.automations import store as automation_store
from app.record import store as record_store

pytestmark = pytest.mark.real_record

INSERT = (
    "INSERT INTO change_record"
    " (actor, run_id, interactive, approval_id, tool, class, decision, status, effect)"
    " VALUES ($1, $2, $3, $4, $5, $6, 'allow', $7, $8) RETURNING id"
)


async def _row(pool, actor, tool, status, *, run_id=None, approval=None, cls=None, effect=None):
    return await pool.fetchval(
        INSERT, actor, run_id, actor == "chat", approval, tool, cls, status, effect
    )


def _window() -> tuple[datetime, datetime]:
    now = datetime.now(UTC)
    return now - timedelta(hours=1), now + timedelta(hours=1)


async def _lines():
    from app.record import digest

    start, end = _window()
    records = [dict(r) for r in await record_store.digest_records(start, end)]
    runs = [dict(r) for r in await record_store.digest_runs(start, end)]
    return digest.build(records, runs, start=start, end=end, timezone="UTC").lines


async def _automation_run(pool, status: str) -> uuid.UUID:
    automation = await pool.fetchval(
        "INSERT INTO automations (name, trigger, action)"
        " VALUES ('Morning brief', '{}', '{}') RETURNING id"
    )
    return await pool.fetchval(
        "INSERT INTO automation_runs (automation_id, triggered_by, status, error)"
        " VALUES ($1, 'schedule', $2, 'RuntimeError: 502') RETURNING id",
        automation,
        status,
    )


async def test_the_digest_lists_unattended_calls_and_leaves_out_chat_reads_and_in_flight(pool):
    filed = await _row(
        pool,
        "automation",
        "vault_file_note",
        "done",
        run_id="notes-filer",
        effect="filed note a.md",
    )
    await _row(pool, "chat", "create_task", "done")
    await _row(pool, "automation", "web_search", "done", cls="read")
    await _row(pool, "automation", "create_task", "checked")

    lines = await _lines()

    assert [(line.id, line.kind, line.who) for line in lines] == [
        (f"record:{filed}", "did", "Notes filer")
    ]


async def test_a_released_call_reads_as_one_approved_ask_on_the_real_rows(pool):
    approval = str(uuid.uuid4())
    held = await _row(pool, "automation", "restart_container", "held", approval=approval)
    await record_store.settle_held(approval, "released")
    await _row(pool, "automation", "restart_container", "done", approval=approval)

    lines = await _lines()

    assert [(line.id, line.kind, line.outcome) for line in lines] == [
        (f"record:{held}", "asked", "approved")
    ]


async def test_a_failed_run_is_read_and_its_verdict_is_set_once(pool):
    run = await _automation_run(pool, "error")
    start, end = _window()

    runs = await record_store.digest_runs(start, end)
    first = await record_store.mark_fine("run", run)
    again = await record_store.mark_fine("run", run)

    assert [r["id"] for r in runs] == [run]
    assert (first[0], again[0]) == ("marked", "already")
    assert first[1] == again[1]


async def test_a_verdict_is_refused_for_chat_a_read_and_a_waiting_ask(pool):
    chat = await _row(pool, "chat", "create_task", "done")
    read = await _row(pool, "automation", "web_search", "done", cls="read")
    held = await _row(pool, "automation", "restart_container", "held", approval=str(uuid.uuid4()))

    states = [(await record_store.mark_fine("record", row_id))[0] for row_id in (chat, read, held)]

    assert states == ["missing", "missing", "held"]


async def test_a_record_row_is_marked_fine_only_once(pool):
    row = await _row(pool, "automation", "create_task", "done")

    first = await record_store.mark_fine("record", row)
    again = await record_store.mark_fine("record", row)

    assert (first[0], again[0]) == ("marked", "already")
    assert first[1] is not None and first[1] == again[1]


async def test_a_released_ask_whose_release_is_still_in_flight_is_held(pool):
    approval = str(uuid.uuid4())
    ask = await _row(pool, "automation", "restart_container", "released", approval=approval)
    release = await _row(pool, "automation", "restart_container", "checked", approval=approval)

    before = await record_store.mark_fine("record", ask)
    await pool.execute("UPDATE change_record SET status = 'done' WHERE id = $1", release)
    after = await record_store.mark_fine("record", ask)

    assert before == ("held", None)
    assert after[0] == "marked"


async def test_reopening_a_held_call_clears_its_verdict(pool):
    approval = str(uuid.uuid4())
    ask = await _row(pool, "automation", "restart_container", "released", approval=approval)
    await _row(pool, "automation", "restart_container", "done", approval=approval)
    assert (await record_store.mark_fine("record", ask))[0] == "marked"

    assert await record_store.reopen_held(approval)

    row = await pool.fetchrow(
        "SELECT status, verdict, verdict_at FROM change_record WHERE id = $1", ask
    )
    assert (row["status"], row["verdict"], row["verdict_at"]) == ("held", None, None)


async def test_reopening_a_run_clears_its_verdict(pool):
    run = await _automation_run(pool, "error")
    assert (await record_store.mark_fine("run", run))[0] == "marked"

    await automation_store.reopen_run(run)

    row = await pool.fetchrow(
        "SELECT status, verdict, verdict_at FROM automation_runs WHERE id = $1", run
    )
    assert (row["status"], row["verdict"], row["verdict_at"]) == ("running", None, None)
