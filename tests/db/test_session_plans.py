"""Session plans on Postgres: migration 067, the upsert, the kept steps, trails and notices."""

import asyncio
import contextlib
import json
import time
import uuid
from datetime import datetime

import asyncpg
import pytest
from fastapi.encoders import jsonable_encoder

from app.activity import live as feed
from app.board import live
from app.devices import service as device_service
from app.devices import store as devices
from app.jobs import store as jobs
from app.migrations import run_migrations
from app.routers import activity
from app.sessions import service

SID = "plan-session"
PENDING, DOING, DONE = "pending", "in_progress", "completed"

_CLEAR = (
    "DELETE FROM agent_session_events",
    "DELETE FROM agent_sessions",
    "DELETE FROM device_commands",
    "DELETE FROM devices",
)


@pytest.fixture
async def db(pool):
    for statement in _CLEAR:
        await pool.execute(statement)
    return pool


@pytest.fixture
def now() -> float:
    return float(int(time.time()) - 600)


def _ev(seq, ts, kind="tool", session_id=SID, **fields):
    base = {"session_id": session_id, "seq": seq, "ts": ts, "kind": kind}
    if kind == "tool":
        base |= {"tool": "Bash"}
    return base | fields


def _plan(seq, ts, *parts, **fields):
    plan = [{"title": title, "status": status} for title, status in parts]
    return _ev(seq, ts, "plan", plan=plan, **fields)


async def _send(*events) -> dict:
    result = await service.ingest(list(events))
    assert result["rejected"] == []
    return result


async def _row(pool, session_id=SID) -> dict:
    row = dict(await pool.fetchrow("SELECT * FROM agent_sessions WHERE session_id=$1", session_id))
    row["plan"] = None if row["plan"] is None else json.loads(row["plan"])
    return row


async def _began(pool) -> list[tuple]:
    return [(p["title"], p["status"], p["began_at"]) for p in (await _row(pool))["plan"] or []]


async def test_migration_067_adds_three_nullable_columns_and_applies_twice(db, database_dsn):
    found = await db.fetch(
        "SELECT column_name, data_type, is_nullable FROM information_schema.columns"
        " WHERE table_name = 'agent_sessions' AND column_name = ANY($1::text[])",
        ["plan", "plan_ts", "plan_seq"],
    )
    assert {r["column_name"]: (r["data_type"], r["is_nullable"]) for r in found} == {
        "plan": ("jsonb", "YES"),
        "plan_ts": ("double precision", "YES"),
        "plan_seq": ("integer", "YES"),
    }

    await db.execute("DELETE FROM schema_migrations WHERE version = 67")
    try:
        await run_migrations(database_dsn)
    except asyncpg.PostgresError as exc:
        raise AssertionError("migration 067 is not safe to run twice") from exc
    assert await db.fetchval("SELECT COUNT(*) FROM schema_migrations WHERE version = 67") == 1


async def test_the_newest_plan_by_ts_and_seq_wins(db, now):
    await _send(_plan(5, now + 20, ("Dig", DOING)))
    for late in (
        _plan(9, now + 10, ("Fill", DOING)),
        _plan(4, now + 20, ("Rake", DOING)),
        _plan(5, now + 20, ("Mow", DOING)),
    ):
        await _send(late)
        assert await _began(db) == [("Dig", DOING, now + 20)]
    row = await _row(db)
    assert (row["plan_ts"], row["plan_seq"]) == (now + 20, 5)

    await _send(_plan(6, now + 20, ("Weed", DOING)))

    assert await _began(db) == [("Weed", DOING, now + 20)]


async def test_began_at_is_carried_from_batch_to_batch_and_other_batches_keep_the_plan(db, now):
    await _send(_plan(1, now, ("Dig", DOING), ("Plant", PENDING)))
    await _send(_ev(2, now + 5))
    await _send(_ev(3, now + 6, "stop"))
    assert await _began(db) == [("Dig", DOING, now), ("Plant", PENDING, None)]

    await _send(_plan(4, now + 10, ("Dig", DONE), ("Plant", DOING)))
    await _send(_plan(5, now + 20, ("Dig", DONE), ("Plant", DONE)))

    assert await _began(db) == [("Dig", DONE, now), ("Plant", DONE, now + 10)]


async def test_a_plan_alone_refreshes_last_heard_and_touches_nothing_else(db, now):
    await _send(
        _ev(1, now, "doing", text="Dig the bed", doing_source="task"),
        _ev(2, now + 1, "question", text="Which bed?"),
        _ev(3, now + 2, "stop", agent_id="a1"),
    )
    await db.execute("UPDATE agent_sessions SET last_heard_at = NOW() - INTERVAL '1 hour'")
    before = await _row(db)

    result = await _send(_plan(4, now + 500, ("Dig", DOING)))

    after = await _row(db)
    assert (result["accepted"], result["stored"]) == (1, 0)
    assert (after["last_heard_at"] - before["last_heard_at"]).total_seconds() > 3000
    kept = ("state", "state_ts", "state_seq", "working_since", "doing", "doing_ts", "question")
    kept += ("question_ts", "cleared_ts", "cleared_seq", "ended_at")
    assert {k: after[k] for k in kept} == {k: before[k] for k in kept}
    assert service.open_question(after)["text"] == "Which bed?"
    assert await db.fetchval("SELECT COUNT(*) FROM agent_session_events") == 3


async def test_the_stored_plan_is_read_under_the_sessions_row_lock(db, now):
    await _send(_plan(1, now, ("Dig", PENDING)))
    held = [{"title": "Dig", "status": DOING, "began_at": now + 15}]
    other = await db.acquire()
    try:
        transaction = other.transaction()
        await transaction.start()
        await other.execute(
            "UPDATE agent_sessions SET plan = $2::jsonb, plan_ts = $3, plan_seq = 0"
            " WHERE session_id = $1",
            SID,
            json.dumps(held),
            now + 15,
        )
        waiting = asyncio.create_task(_send(_plan(2, now + 20, ("Dig", DONE))))
        await asyncio.sleep(0.5)
        assert not waiting.done()
        await transaction.commit()
        await asyncio.wait_for(waiting, 10)
    finally:
        await db.release(other)

    assert await _began(db) == [("Dig", DONE, now + 15)]


async def test_the_main_thread_keeps_a_thousand_steps_and_a_subagent_eighty(db, now):
    main = [_ev(n, now + n / 10) for n in range(1005)]
    sub = [_ev(2000 + n, now + n / 10, agent_id="a1") for n in range(85)]

    await _send(*main, *sub)

    rows = await db.fetch(
        "SELECT agent_id, COUNT(*) AS kept, MIN(seq) AS oldest FROM agent_session_events"
        " GROUP BY agent_id"
    )
    assert {r["agent_id"]: (r["kept"], r["oldest"]) for r in rows} == {
        "": (1000, 5),
        "a1": (80, 2005),
    }


async def _open_rows() -> dict[str, dict]:
    payload = jsonable_encoder(await live.summary())
    assert payload["degraded"] == []
    return {u["id"]: u for u in payload["open"]}


async def test_the_live_row_reads_the_stored_plan_until_every_part_is_completed(db, now):
    await _send(_plan(1, now, ("Dig", DOING), ("Plant", PENDING)))

    plan = (await _open_rows())[SID]["plan"]

    assert [(p["title"], p["status"]) for p in plan] == [("Dig", DOING), ("Plant", PENDING)]
    assert datetime.fromisoformat(plan[0]["began_at"]).timestamp() == now
    assert plan[1]["began_at"] is None

    await _send(_plan(2, now + 10, ("Dig", DONE), ("Plant", DONE)))

    assert (await _open_rows())[SID]["plan"] is None
    detail = jsonable_encoder(await service.detail(SID, []))
    assert [p["status"] for p in detail["plan"]] == [DONE, DONE]


async def test_each_sessions_trail_groups_its_main_threads_tool_steps_in_order(db, now):
    def tool(seq, name, **fields):
        return _ev(seq, now + seq, tool=name, **fields)

    await _send(tool(6, "Bash", error=True), tool(7, "Read"))
    await _send(
        tool(1, "Read"),
        tool(2, "Read"),
        _ev(3, now + 3, "prompt"),
        tool(4, "Read"),
        tool(5, "Bash"),
        tool(8, "Grep", agent_id="a1"),
        tool(9, "Read"),
        _ev(1, now, "prompt", session_id="quiet"),
        _ev(1, now, session_id="helped", agent_id="a1"),
        _ev(1, now, session_id="other", tool="Edit"),
    )

    rows = await _open_rows()

    assert rows[SID]["trail"] == [["Read", 3, 0], ["Bash", 2, 1], ["Read", 2, 0]]
    assert rows["other"]["trail"] == [["Edit", 1, 0]]
    assert (rows["quiet"]["trail"], rows["helped"]["trail"]) == (None, None)


async def test_a_trail_counts_how_many_calls_in_a_run_failed(db, now):
    await _send(*(_ev(n, now + n, error=n < 2) for n in range(3)))

    assert (await _open_rows())[SID]["trail"] == [["Bash", 3, 2]]


async def test_a_trail_covers_only_the_steps_still_kept(db, now):
    old = [_ev(n, now + n / 10, tool="Read") for n in range(3)]
    new = [_ev(n, now + n / 10) for n in range(3, 1003)]

    await _send(*old, *new)

    assert (await _open_rows())[SID]["trail"] == [["Bash", 1000, 0]]


async def test_a_running_jobs_trail_comes_from_its_job_events(db):
    job = await jobs.create_job(
        kind="code_task",
        agent="claude",
        model="sonnet",
        profile="review",
        title="Check the notes",
        prompt="Check the notes",
        params={},
        requested_by="console",
        status="running",
    )
    for name in ("Read", "Read", "Bash"):
        block = {"type": "tool_use", "name": name, "input": {"path": "notes.txt"}}
        await db.execute(
            "INSERT INTO job_events (job_id, event) VALUES ($1, $2::jsonb)",
            job["id"],
            json.dumps({"type": "assistant", "message": {"content": [block]}}),
        )
    try:
        row = (await _open_rows())[str(job["id"])]

        assert (row["trail"], row["plan"]) == ([["Read", 2, 0], ["Bash", 1, 0]], None)
    finally:
        await db.execute("UPDATE jobs SET status = 'cancelled' WHERE id = $1", job["id"])


class _Connected:
    async def is_disconnected(self) -> bool:
        return False


class Stream:
    """GET /activity/stream as a connected page reads it."""

    def __init__(self, pool) -> None:
        self.pool = pool
        self.chunks: list[str] = []
        self.taken = 0

    def data(self, event: str) -> list[dict]:
        head = f"event: {event}\n"
        return [json.loads(c.split("data: ", 1)[1]) for c in self.chunks if c.startswith(head)]

    async def reached(self, mark: str) -> bool:
        await self.pool.execute("SELECT pg_notify('activity_step', $1)", json.dumps({"m": mark}))
        for _ in range(40):
            await asyncio.sleep(0.05)
            if {"m": mark} in self.data("step"):
                return True
        return False

    async def notices(self) -> list[dict]:
        """The `session` events committed since the last call."""
        assert await self.reached(uuid.uuid4().hex), "the stream stopped passing steps on"
        await asyncio.sleep(0.2)
        found = self.data("session")[self.taken :]
        self.taken += len(found)
        return found

    async def named(self) -> list[str]:
        found = await self.notices()
        assert all(set(n) == {"session_ids"} for n in found)
        return sorted(i for n in found for i in n["session_ids"])


@pytest.fixture
async def stream(db, database_dsn, monkeypatch):
    monkeypatch.setattr(feed.settings, "database_url", database_dsn)
    await feed.start()
    response = await activity.stream(_Connected(), after_id=None)
    seen = Stream(db)

    async def read():
        async for chunk in response.body_iterator:
            seen.chunks.append(chunk)

    reader = asyncio.create_task(read())
    try:
        for _ in range(5):
            if await seen.reached(uuid.uuid4().hex):
                break
        else:
            raise AssertionError("the listener never connected")
        await asyncio.sleep(0.5)
        yield seen
    finally:
        listener = feed._task
        await feed.stop()
        reader.cancel()
        for task in (reader, listener):
            with contextlib.suppress(asyncio.CancelledError):
                await task


async def test_a_stored_batch_sends_one_notice_naming_its_sessions_and_nothing_else(stream, now):
    await _send(
        _ev(1, now, session_id="s1", target="/work/notes.txt", text="private words"),
        _ev(2, now, session_id="s1"),
        _ev(1, now, "question", session_id="s2", text="Which bed?"),
    )

    [notice] = await stream.notices()

    assert set(notice) == {"session_ids"}
    assert sorted(notice["session_ids"]) == ["s1", "s2"]


async def test_a_batch_that_is_only_a_plan_sends_the_notice(stream, now):
    await _send(_plan(1, now, ("Dig", DOING)))

    assert await stream.named() == [SID]


async def test_a_batch_with_nothing_valid_sends_none(stream, now):
    await service.ingest([_ev(1, now, "dance")])

    assert await stream.notices() == []


async def test_a_batch_that_rolls_back_sends_none(stream, db, now):
    await db.execute(
        "CREATE FUNCTION refuse_step() RETURNS trigger LANGUAGE plpgsql AS"
        " $$ BEGIN RAISE EXCEPTION 'refused'; END $$"
    )
    await db.execute(
        "CREATE TRIGGER refuse_step BEFORE INSERT ON agent_session_events"
        " FOR EACH ROW EXECUTE FUNCTION refuse_step()"
    )
    try:
        with pytest.raises(asyncpg.RaiseError):
            await service.ingest([_ev(1, now)])

        assert await stream.notices() == []
    finally:
        await db.execute("DROP FUNCTION refuse_step() CASCADE")


@pytest.mark.parametrize("filler", ["x", "\U0001f600"], ids=["ascii", "four-byte"])
async def test_more_ids_than_one_payload_holds_are_split_across_notices(stream, now, filler):
    ids = [f"{n:03d}" + filler * 197 for n in range(200)]

    await _send(*(_ev(1, now, session_id=i) for i in ids))

    found = await stream.notices()
    assert len(found) > 1
    assert all(set(n) == {"session_ids"} for n in found)
    assert sorted(i for n in found for i in n["session_ids"]) == ids


async def _computer(name: str = "PC") -> tuple[uuid.UUID, uuid.UUID]:
    device_id = await devices.insert(name, "desktop", "windows", uuid.uuid4().hex)
    await devices.approve(device_id)
    conn_id = uuid.uuid4()
    await devices.hello(device_id, conn_id, "windows", "1.0", [])
    return device_id, conn_id


def _listed(session_id: str, status: str = "busy", **fields) -> dict:
    return {"id": session_id, "status": status, "name": "Walk planner"} | fields


async def _frame(device_id, conn_id, *entries) -> bool:
    frame = {"type": "sessions", "sessions": list(entries)}
    return await device_service.record(device_id, conn_id, frame)


async def test_a_computers_frame_names_only_the_sessions_whose_rows_it_changed(stream):
    pc = await _computer()
    s1, s2 = _listed("s1"), _listed("s2")

    async def after(*entries) -> list[str]:
        await _frame(*pc, *entries)
        return await stream.named()

    assert await after(s1, s2) == ["s1", "s2"]
    assert await after(s1, s2) == []
    waiting = _listed("s1", "waiting", waiting_for="input needed")
    assert await after(waiting, s2) == ["s1"]
    assert await after(waiting | {"waiting_for": "dialog open"}, s2) == ["s1"]
    renamed = waiting | {"waiting_for": "dialog open", "name": "Bed planner"}
    assert await after(renamed, s2) == ["s1"]
    unnamed = {k: v for k, v in renamed.items() if k != "name"}
    assert await after(unnamed, s2) == []
    assert await after(unnamed) == ["s2"]
    assert await after(unnamed) == []
    assert await after(unnamed, s2) == ["s2"]
    assert await after() == ["s1", "s2"]
    assert await after() == []


async def test_a_superseded_socket_sends_no_notice(stream):
    device_id, _ = await _computer()

    assert await _frame(device_id, uuid.uuid4(), _listed("s1")) is False

    assert await stream.notices() == []


async def test_a_frame_that_swaps_sixty_sessions_names_all_of_them_in_several_notices(stream):
    pc = await _computer()
    first = [f"{n:02d}" + "a" * 62 for n in range(60)]
    second = [f"{n:02d}" + "b" * 62 for n in range(60)]
    await _frame(*pc, *map(_listed, first))
    assert await stream.named() == sorted(first)

    await _frame(*pc, *map(_listed, second))

    assert await stream.named() == sorted(first + second)
