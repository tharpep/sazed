"""The change record closes every row (card 2aef04b0): the reaper's three new sweeps, migration 052
and the run id and taint a parked chat confirmation carries to its row."""

import json
import re
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.agent import loop
from app.agents import approvals
from app.board import dispatch
from app.config import Settings, settings
from app.jobs import reaper, store
from app.record import store as record_store
from app.sessions import quiet

MIGRATIONS = Path(__file__).parent.parent / "app" / "migrations"
SID = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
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
