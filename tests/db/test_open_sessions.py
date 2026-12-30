"""The open sessions a computer reports, and the live board's reads of them, on Postgres."""

import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.devices import store as devices
from app.sessions import service
from app.sessions import store as sessions

STARTED = datetime(2026, 12, 29, 9, 0, tzinfo=UTC)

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


async def _device(name: str = "PC", *, approved: bool = True) -> tuple[uuid.UUID, uuid.UUID]:
    device_id = await devices.insert(name, "desktop", "windows", uuid.uuid4().hex)
    if approved:
        await devices.approve(device_id)
    conn_id = uuid.uuid4()
    await devices.hello(device_id, conn_id, "windows", "1.0", [])
    return device_id, conn_id


def _row(session_id: str, status: str = "busy", **fields) -> dict:
    return {
        "id": session_id,
        "name": "Trail map runner setup",
        "status": status,
        "waiting_for": None,
        "started_at": STARTED,
    } | fields


async def _reports() -> dict[str, dict]:
    return {r["session_id"]: r for r in await sessions.open_reports(24)}


async def _sessions_at(pool, device_id):
    return await pool.fetchval("SELECT sessions_at FROM devices WHERE id = $1", device_id)


async def test_a_first_frame_stores_each_session_as_open_with_its_computer(db):
    device_id, conn_id = await _device()

    assert await devices.set_open_sessions(device_id, conn_id, [_row("s1")]) is True

    row = (await _reports())["s1"]
    assert (row["name"], row["status"], row["waiting_for"]) == (
        "Trail map runner setup",
        "busy",
        None,
    )
    assert (row["started_at"], row["since"], row["open"]) == (STARTED, None, True)
    assert row["device_name"] == "PC"
    assert row["heard_at"] == row["device_heard_at"] == await _sessions_at(db, device_id)
    assert (await devices.get(device_id))["last_seen_at"] == row["heard_at"]


async def test_since_moves_only_when_the_status_changes(db):
    device_id, conn_id = await _device()
    later = STARTED + timedelta(hours=1)

    async def send(*rows):
        await devices.set_open_sessions(device_id, conn_id, list(rows))
        return (await _reports())["s1"]

    first = await send(_row("s1"))
    same = await send(_row("s1"))
    assert same["since"] is None
    assert same["heard_at"] > first["heard_at"]

    waiting = _row("s1", "waiting", name=None, waiting_for="input needed", started_at=later)
    changed = await send(waiting)
    assert changed["since"] == changed["heard_at"]
    assert changed["name"] == "Trail map runner setup"
    assert (changed["status"], changed["waiting_for"], changed["started_at"]) == (
        "waiting",
        "input needed",
        later,
    )

    assert (await send(waiting))["since"] == changed["since"]


async def test_an_unlisted_session_closes_keeping_heard_at_and_can_reopen(db):
    device_id, conn_id = await _device()
    await devices.set_open_sessions(device_id, conn_id, [_row("s1"), _row("s2")])
    listed = (await _reports())["s2"]["heard_at"]

    await devices.set_open_sessions(device_id, conn_id, [_row("s1")])
    rows = await _reports()
    assert (rows["s1"]["open"], rows["s2"]["open"]) == (True, False)
    assert rows["s2"]["heard_at"] == listed
    assert rows["s2"]["device_heard_at"] > listed

    await devices.set_open_sessions(device_id, conn_id, [])
    assert [r["open"] for r in (await _reports()).values()] == [False, False]

    await devices.set_open_sessions(device_id, conn_id, [_row("s2")])
    again = (await _reports())["s2"]
    assert again["open"] is True
    assert again["since"] == again["heard_at"]


async def test_a_superseded_socket_changes_nothing(db):
    device_id, conn_id = await _device()

    assert await devices.set_open_sessions(device_id, uuid.uuid4(), [_row("s1")]) is False
    assert await _reports() == {}
    assert await _sessions_at(db, device_id) is None

    await devices.set_open_sessions(device_id, conn_id, [_row("s1")])
    at = await _sessions_at(db, device_id)

    assert await devices.set_open_sessions(device_id, uuid.uuid4(), []) is False
    assert (await _reports())["s1"]["open"] is True
    assert await _sessions_at(db, device_id) == at


async def test_one_computer_never_closes_anothers_sessions(db):
    pc, pc_conn = await _device("PC")
    laptop, laptop_conn = await _device("Laptop")

    await devices.set_open_sessions(pc, pc_conn, [_row("s1")])
    await devices.set_open_sessions(laptop, laptop_conn, [_row("s2")])
    await devices.set_open_sessions(laptop, laptop_conn, [])

    found = {k: (r["device_name"], r["open"]) for k, r in (await _reports()).items()}
    assert found == {"s1": ("PC", True), "s2": ("Laptop", False)}


async def test_reports_last_heard_before_the_window_are_left_out(db):
    device_id, conn_id = await _device()
    await devices.set_open_sessions(device_id, conn_id, [_row("s1"), _row("s2")])
    await db.execute(
        "UPDATE open_sessions SET heard_at = NOW() - INTERVAL '25 hours' WHERE session_id = 's1'"
    )

    assert list(await _reports()) == ["s2"]


async def test_helpers_gives_each_subagent_heard_since_with_its_start_stop_and_last(db):
    now = time.time()

    def event(seq, ago, kind, agent_id=None, session_id="s1", **fields):
        base = {"session_id": session_id, "seq": seq, "ts": now - ago, "kind": kind}
        if kind == "tool":
            base |= {"tool": "Bash"}
        return base | {"agent_id": agent_id} | fields

    await service.ingest(
        [
            event(1, 4000, "tool", "stale"),
            event(2, 900, "agent_start", "again", agent_type="Plan"),
            event(3, 800, "agent_stop", "again"),
            event(4, 600, "agent_start", "again", agent_type="Plan"),
            event(5, 300, "agent_start", "back", agent_type="Explore"),
            event(6, 200, "agent_stop", "back"),
            event(7, 100, "tool", "back"),
            event(8, 50, "agent_stop", "lost"),
            event(9, 10, "tool"),
            event(1, 10, "agent_start", "elsewhere", session_id="s2"),
        ]
    )

    rows = await sessions.helpers(["s1"], now - 1800)

    def seconds_ago(value):
        return None if value is None else round(now - value)

    assert {
        r["agent_id"]: (
            r["session_id"],
            r["agent_type"],
            seconds_ago(r["started_ts"]),
            seconds_ago(r["stopped_ts"]),
            seconds_ago(r["last_ts"]),
        )
        for r in rows
    } == {
        "again": ("s1", "Plan", 600, 800, 600),
        "back": ("s1", "Explore", 300, 200, 100),
        "lost": ("s1", None, None, 50, 50),
    }
    assert len(rows) == 3


async def test_computers_are_the_approved_devices_that_sent_a_frame_in_the_window(db):
    pc, pc_conn = await _device("PC")
    unapproved, unapproved_conn = await _device("Unapproved", approved=False)
    old, old_conn = await _device("Old")
    await _device("Silent")
    await devices.set_open_sessions(pc, pc_conn, [])
    await devices.set_open_sessions(unapproved, unapproved_conn, [])
    await devices.set_open_sessions(old, old_conn, [])
    await db.execute(
        "UPDATE devices SET sessions_at = NOW() - INTERVAL '25 hours' WHERE id = $1", old
    )

    found = await sessions.computers(24)

    assert [(c["name"], c["heard_at"]) for c in found] == [("PC", await _sessions_at(db, pc))]
