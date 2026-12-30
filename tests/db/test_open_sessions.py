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


async def test_closed_at_is_set_at_the_close_kept_by_later_frames_and_cleared_once_listed(db):
    device_id, conn_id = await _device()

    async def send(*rows):
        await devices.set_open_sessions(device_id, conn_id, list(rows))
        return (await _reports())["s1"]

    assert (await send(_row("s1")))["closed_at"] is None

    closed = await send()
    assert closed["open"] is False
    assert closed["closed_at"] == closed["device_heard_at"]

    later = await send()
    assert later["device_heard_at"] > closed["device_heard_at"]
    assert later["closed_at"] == closed["closed_at"]

    again = await send(_row("s1"))
    assert (again["open"], again["closed_at"]) == (True, None)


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


async def test_a_close_noticed_inside_the_window_is_kept_however_old_the_last_report(db):
    device_id, conn_id = await _device()
    await devices.set_open_sessions(device_id, conn_id, [_row("s1")])
    await db.execute(
        "UPDATE open_sessions SET open = FALSE, heard_at = NOW() - INTERVAL '25 hours',"
        " closed_at = NOW() - INTERVAL '20 hours' WHERE session_id = 's1'"
    )

    assert list(await _reports()) == ["s1"]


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
            seconds_ago(r["first_ts"]),
        )
        for r in rows
    } == {
        "again": ("s1", "Plan", 600, 800, 600, 900),
        "back": ("s1", "Explore", 300, 200, 100, 300),
        "lost": ("s1", None, None, 50, 50, 50),
    }
    assert len(rows) == 3


async def test_helpers_first_ts_is_the_oldest_kept_step_once_the_start_is_pruned(db):
    now = time.time()
    kept = sessions.STEPS_PER_AGENT
    agent = {"session_id": "s1", "agent_id": "long", "agent_type": "Explore"}
    start = agent | {"seq": 1, "ts": now - 1000, "kind": "agent_start"}
    tools = [
        agent | {"seq": n + 2, "ts": now - 900 + n, "kind": "tool", "tool": "Bash"}
        for n in range(kept)
    ]

    await service.ingest([start, *tools])

    [row] = await sessions.helpers(["s1"], now - 1800)
    assert (row["started_ts"], row["stopped_ts"]) == (None, None)
    assert round(now - row["first_ts"]) == 900
    assert round(now - row["last_ts"]) == 900 - (kept - 1)


@pytest.mark.parametrize(
    ("status", "hooked", "set_at_once"),
    [
        pytest.param("waiting", False, True, id="waiting-with-no-hook-record"),
        pytest.param("waiting", True, False, id="waiting-with-a-hook-record"),
        pytest.param("busy", False, False, id="busy"),
    ],
)
async def test_since_is_set_on_insert_only_for_a_wait_with_no_hook_record(
    db, status, hooked, set_at_once
):
    device_id, conn_id = await _device()
    if hooked:
        step = {"session_id": "s1", "seq": 1, "ts": time.time(), "kind": "tool", "tool": "Bash"}
        await service.ingest([step])
    assert (await sessions.get("s1") is not None) is hooked

    await devices.set_open_sessions(device_id, conn_id, [_row("s1", status)])

    row = (await _reports())["s1"]
    assert row["since"] == (row["heard_at"] if set_at_once else None)


async def test_a_newer_report_takes_a_session_over_and_the_older_computer_cannot_close_it(db):
    pc, pc_conn = await _device("PC")
    laptop, laptop_conn = await _device("Laptop")
    await devices.set_open_sessions(pc, pc_conn, [_row("s1")])

    await devices.set_open_sessions(laptop, laptop_conn, [_row("s1")])
    taken = (await _reports())["s1"]
    assert (taken["device_id"], taken["device_name"], taken["open"]) == (laptop, "Laptop", True)

    await devices.set_open_sessions(pc, pc_conn, [])

    after = (await _reports())["s1"]
    assert (after["device_id"], after["open"]) == (laptop, True)
    assert after["heard_at"] == taken["heard_at"]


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
