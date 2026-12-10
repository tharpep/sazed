"""The change record closes every row (card 2aef04b0): the reaper's three new sweeps, migration 052
and the run id and taint a parked chat confirmation carries to its row."""

import asyncio
import json
import re
import uuid
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.agent import holds, loop, tools
from app.agent.context import ToolContext
from app.agents import approvals
from app.board import dispatch
from app.config import Settings, settings
from app.jobs import reaper, store
from app.record import store as record_store
from app.sessions import quiet
from tests.test_change_record import _http

MIGRATIONS = Path(__file__).parent.parent / "app" / "migrations"
SID = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
TIMEOUT = 900
SWEEPS = ["sweep_interrupted", "recover_stranded", "expire_old"]


@pytest.fixture
def calls(monkeypatch):
    """Every reaper step stubbed; the list fills with (step, args) in the order they run."""
    seen: list[tuple] = []

    def stub(module, name):
        async def step(*args, **kwargs):
            seen.append((name, args))
            return []

        monkeypatch.setattr(module, name, step)

    stub(store, "expire_stale")
    stub(dispatch, "reap_silent")
    stub(quiet, "alert_once")
    stub(record_store, "sweep_interrupted")
    stub(approvals, "recover_stranded")
    stub(approvals, "expire_old")
    return seen


def _ran(calls) -> dict[str, tuple]:
    return {label: args for label, args in calls}


def test_the_change_record_timeout_is_a_setting_that_defaults_to_fifteen_minutes():
    assert Settings(_env_file=None).change_record_timeout_s == 900


async def test_one_pass_sweeps_recovers_and_expires_and_returns_true(calls, monkeypatch):
    monkeypatch.setattr(settings, "change_record_timeout_s", 321)

    assert await reaper.reap_once() is True

    ran = _ran(calls)
    assert ran["sweep_interrupted"] == (321,)
    assert ran["recover_stranded"] == (321,)
    assert ran["expire_old"] == ()
    assert sorted(label for label, _ in calls if label in SWEEPS) == sorted(SWEEPS)


@pytest.mark.parametrize("broken", SWEEPS)
async def test_a_pass_returns_false_when_any_one_sweep_raises(calls, monkeypatch, broken):
    module = record_store if broken == "sweep_interrupted" else approvals

    async def fails(*args):
        raise RuntimeError("db down")

    monkeypatch.setattr(module, broken, fails)

    assert await reaper.reap_once() is False


@pytest.mark.parametrize("broken", SWEEPS)
async def test_a_failing_sweep_does_not_stop_the_other_two(calls, monkeypatch, broken):
    module = record_store if broken == "sweep_interrupted" else approvals

    async def fails(*args):
        raise RuntimeError("db down")

    monkeypatch.setattr(module, broken, fails)

    await reaper.reap_once()

    assert {label for label, _ in calls} >= set(SWEEPS) - {broken}


@pytest.fixture
def sql_052() -> str:
    [path] = MIGRATIONS.glob("052_*.sql")
    return " ".join(re.sub(r"--[^\n]*", "", path.read_text(encoding="utf-8")).split())


def _statuses(sql: str) -> set[str]:
    [listed] = re.findall(r"CHECK \(status IN \(([^)]*)\)\)", sql, flags=re.IGNORECASE)
    return set(re.findall(r"'([a-z_]+)'", listed))


def test_migration_052_widens_the_status_check_by_interrupted(sql_052):
    seven = _statuses(
        " ".join((MIGRATIONS / "050_change_record.sql").read_text(encoding="utf-8").split())
    )
    assert len(seven) == 7
    assert _statuses(sql_052) == seven | {"interrupted"}


def test_migration_052_drops_the_old_check_before_adding_the_new_one(sql_052):
    drop = "ALTER TABLE change_record DROP CONSTRAINT IF EXISTS change_record_status_check"
    assert drop in sql_052
    add = re.search(r"ALTER TABLE change_record ADD (CONSTRAINT \w+ )?CHECK", sql_052)
    assert add is not None
    assert sql_052.index(drop) < add.start()


@pytest.mark.parametrize(
    "line",
    [
        "alter table pending_actions add column if not exists run_id text",
        "alter table pending_actions add column if not exists tainted boolean not null "
        "default false",
    ],
)
def test_migration_052_adds_the_park_columns_so_it_can_run_twice(sql_052, line):
    assert line in sql_052.lower()


class FakePool:
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    async def execute(self, sql, *args):
        self.calls.append((sql, args))

    async def fetch(self, sql, *args):
        return self.rows


def _parked_row(tainted: bool) -> dict:
    return {
        "id": uuid.uuid4(),
        "tool_name": "restart_container",
        "tool_input": json.dumps({"id": 1}),
        "device": None,
        "run_id": "run-7",
        "tainted": tainted,
    }


@pytest.mark.parametrize("tainted", [True, False])
async def test_a_confirmed_action_runs_in_the_run_and_taint_it_was_parked_with(
    monkeypatch, tainted
):
    contexts = []

    async def fake_execute_tool(name, tool_input, ctx):
        contexts.append(ctx)
        return SimpleNamespace(content="done", status="success", error=None, duration_ms=1)

    monkeypatch.setattr(loop, "execute_tool", fake_execute_tool)
    row = _parked_row(tainted)

    assert await loop._handle_pending_actions(FakePool([row]), SID, "yes", None) == (
        "Confirmed. done"
    )

    [ctx] = contexts
    assert ctx.run_id == "run-7"
    assert ctx.tainted is tainted
    assert ctx.approval == str(row["id"])
    assert (ctx.actor, ctx.session_id, ctx.interactive) == ("chat", str(SID), True)


@pytest.mark.parametrize("tainted", [True, False])
async def test_parking_stores_the_run_and_the_taint_beside_the_device(tainted):
    pool = FakePool([])
    block = SimpleNamespace(name="restart_container", input={"vmid": 104})

    await loop._park_for_confirmation(pool, SID, block, "console:desk", "run-7", tainted)

    [(sql, args)] = pool.calls
    assert "INSERT INTO pending_actions" in sql
    assert args == (
        SID,
        "restart_container",
        json.dumps({"vmid": 104}),
        "console:desk",
        "run-7",
        tainted,
    )


THINK = ToolContext("think", str(SID), "run-1", False)
FILE_CALL = ("create_file", {"name": "n.md", "content": "x"})
READ = ("get_tasks", {"list_id": "l-1"})
HELD_UNDER = {
    "pause": (FILE_CALL, ["create_file"], ["create_file"]),
    "allow": (FILE_CALL, ["create_file"], []),
    "read": (READ, ["get_tasks"], []),
}


@pytest.fixture
def gateway(monkeypatch):
    send = AsyncMock(return_value=_http(200, {"id": "ev-1"}))
    monkeypatch.setattr(tools, "_send_gateway_request", send)
    monkeypatch.setattr(tools, "get_client", lambda: AsyncMock())
    tools.clear_tool_cache()
    yield send
    tools.clear_tool_cache()


@pytest.fixture
def events(monkeypatch, memory_record, gateway) -> list[str]:
    """The order of consume and gateway calls, as 'consume' and 'dispatch'."""
    seen: list[str] = []
    consume = memory_record.consume_approval

    async def consuming(*args, **kwargs):
        seen.append("consume")
        return await consume(*args, **kwargs)

    async def sending(*args, **kwargs):
        seen.append("dispatch")
        return _http(200, {"id": "ev-1"})

    monkeypatch.setattr(record_store, "consume_approval", consuming)
    gateway.side_effect = sending
    return seen


async def _held_then_approved(memory_record, monkeypatch, case: str) -> dict:
    """Hold a call under the settings it pauses with, approve it, and leave the settings the
    release will meet."""
    (tool, args), pauses, at_release = HELD_UNDER[case]
    monkeypatch.setattr(settings, "sensitive_tools", pauses)
    await tools.execute_tool(tool, args, THINK)
    [approval_id] = memory_record.approvals
    memory_record.approvals[approval_id]["status"] = "approved"
    monkeypatch.setattr(settings, "sensitive_tools", at_release)
    return {
        "id": uuid.UUID(approval_id),
        "payload": memory_record.approvals[approval_id]["payload"],
    }


@pytest.mark.parametrize("case", HELD_UNDER)
async def test_a_release_consumes_its_approval_before_the_tool_runs_whatever_the_verdict(
    events, memory_record, monkeypatch, case
):
    row = await _held_then_approved(memory_record, monkeypatch, case)

    result = await holds.release(row)

    assert result.ran is True
    assert memory_record.approvals[str(row["id"])]["consumed"] is True
    assert "consume" in events
    assert events.index("consume") < events.index("dispatch")
    assert events.count("dispatch") == 1


@pytest.mark.parametrize("failure", ["raises", "refuses"])
@pytest.mark.parametrize("case", HELD_UNDER)
async def test_a_release_whose_consume_fails_does_not_run_the_tool(
    events, gateway, memory_record, monkeypatch, case, failure
):
    row = await _held_then_approved(memory_record, monkeypatch, case)

    async def broken(*args, **kwargs):
        if failure == "raises":
            raise RuntimeError("db down")
        return False

    monkeypatch.setattr(record_store, "consume_approval", broken)
    monkeypatch.setattr(approvals, "reopen", AsyncMock(return_value=True))
    monkeypatch.setattr(record_store, "reopen_held", AsyncMock(return_value=True))

    try:
        await holds.release(row)
    except RuntimeError:
        pass

    gateway.assert_not_awaited()
    assert events == []


@pytest.mark.parametrize("case", HELD_UNDER)
async def test_a_release_whose_consume_fails_puts_its_row_back_to_held_for_a_later_approve(
    events, gateway, memory_record, monkeypatch, case
):
    row = await _held_then_approved(memory_record, monkeypatch, case)
    consume = record_store.consume_approval
    reopened: list[str] = []

    async def reopen_held(approval_id: str) -> bool:
        reopened.append(approval_id)
        for held in memory_record.rows:
            if held["approval"] == approval_id and held["status"] == "released":
                held["status"] = "held"
        return True

    async def broken(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(record_store, "consume_approval", broken)
    monkeypatch.setattr(approvals, "reopen", AsyncMock(return_value=True))
    monkeypatch.setattr(record_store, "reopen_held", reopen_held)
    try:
        await holds.release(row)
    except RuntimeError:
        pass

    assert reopened == [str(row["id"])]
    assert memory_record.rows[0]["status"] == "held"
    gateway.assert_not_awaited()

    monkeypatch.setattr(record_store, "consume_approval", consume)
    result = await holds.release(row)

    assert result.ran is True
    assert events.count("dispatch") == 1


class RecoveryPool:
    """A pool whose UPDATE ... RETURNING answers with the approvals just put back to pending."""

    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows

    async def fetch(self, sql, *args):
        return self.rows

    async def execute(self, sql, *args):
        return "UPDATE 1"


def _stranded_row(tool: str, actor: str) -> dict:
    args = {"vmid": 104}
    payload = {
        "tool": tool,
        "args": args,
        "args_hash": record_store.args_hash(args),
        "actor": actor,
        "session_id": str(SID),
        "run_id": "run-1",
        "interactive": False,
        "reason": "",
        "tainted": False,
    }
    return {
        "id": uuid.uuid4(),
        "kind": "held_action",
        "status": "pending",
        "title": f"{actor} wants to run {tool}",
        "payload": json.dumps(payload),
    }


async def _let_pushes_finish() -> None:
    for _ in range(5):
        await asyncio.sleep(0)
    if tools._push_tasks:
        await asyncio.gather(*tools._push_tasks, return_exceptions=True)


@pytest.fixture
def reopened_rows(monkeypatch) -> AsyncMock:
    reopen = AsyncMock(return_value=True)
    monkeypatch.setattr(record_store, "reopen_held", reopen)
    return reopen


async def test_recovery_sends_one_phone_push_per_approval_it_reopens(
    monkeypatch, held_pushes, reopened_rows
):
    rows = [_stranded_row("restart_container", "think"), _stranded_row("start_container", "chat")]
    monkeypatch.setattr(approvals, "get_pool", lambda: RecoveryPool(rows))

    await approvals.recover_stranded(TIMEOUT)
    await _let_pushes_finish()

    assert Counter(c.args for c in held_pushes.await_args_list) == Counter(
        [
            (
                "permission",
                "Held: restart_container",
                "think is waiting for your approval in the console.",
            ),
            (
                "permission",
                "Held: start_container",
                "chat is waiting for your approval in the console.",
            ),
        ]
    )


async def test_recovery_with_nothing_stranded_sends_no_push(
    monkeypatch, held_pushes, reopened_rows
):
    monkeypatch.setattr(approvals, "get_pool", lambda: RecoveryPool([]))

    await approvals.recover_stranded(TIMEOUT)
    await _let_pushes_finish()

    held_pushes.assert_not_awaited()


async def test_a_failed_recovery_push_does_not_stop_the_recovery(
    monkeypatch, held_pushes, reopened_rows
):
    held_pushes.side_effect = RuntimeError("gateway down")
    rows = [_stranded_row("restart_container", "think"), _stranded_row("start_container", "chat")]
    monkeypatch.setattr(approvals, "get_pool", lambda: RecoveryPool(rows))

    await approvals.recover_stranded(TIMEOUT)
    await _let_pushes_finish()

    assert reopened_rows.await_count == 2
    assert held_pushes.await_count == 2


async def test_a_release_of_an_unknown_tool_does_not_run(monkeypatch):
    """A release naming a tool a deploy removed reports ran=False, so _recover reopens it once."""
    dispatch_mock = AsyncMock()
    monkeypatch.setattr(tools, "_dispatch", dispatch_mock)
    ctx = ToolContext("think", None, "run-1", False, approval=str(uuid.uuid4()), releasing=True)
    result = await tools.execute_tool("no_such_tool", {}, ctx)
    assert (result.ran, result.status) == (False, "error")
    dispatch_mock.assert_not_awaited()
