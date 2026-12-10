"""The change record closes every row on Postgres: the interrupted sweep, hold expiry through the
reaper, recovery of approvals that nothing consumed, and the run and taint a park carries."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from app.abilities import classification
from app.agent import loop, tools
from app.agent.context import ToolContext
from app.agents import approvals
from app.config import settings
from app.jobs import reaper
from app.policy import Decision
from app.record import store
from app.routers import approvals as approvals_router
from app.sessions import quiet
from tests.conftest import sensitive
from tests.test_change_record import _http

pytestmark = pytest.mark.real_record

EMAIL = {"to": "a@example.com", "subject": "hi", "body": "hi"}
PAUSE = Decision("pause", "send_email needs confirmation")
ALLOW = Decision("allow")
TIMEOUT_S = 900
LONG_AGO = "now() - interval '1 hour'"


async def _session(pool) -> str:
    session_id = uuid.uuid4()
    await pool.execute("INSERT INTO sessions (id) VALUES ($1)", session_id)
    return str(session_id)


async def _record_row(pool, status: str, age: str = LONG_AGO) -> int:
    """A change_record row in this status, started `age` ago."""
    ctx = ToolContext("chat", None, "run-1", True)
    row_id = await store.open_row(ctx, "create_task", {}, classification("create_task"), ALLOW)
    if status in ("done", "failed"):
        await store.close_row(row_id, status, "x")
    await pool.execute(f"UPDATE change_record SET at = {age} WHERE id = $1", row_id)
    return row_id


async def _row(pool, row_id: int):
    return await pool.fetchrow(
        "SELECT status, finished_at FROM change_record WHERE id = $1", row_id
    )


async def test_the_sweep_closes_an_old_checked_row_as_interrupted_with_a_finish_time(pool):
    row_id = await _record_row(pool, "checked")

    await store.sweep_interrupted(TIMEOUT_S)

    row = await _row(pool, row_id)
    assert row["status"] == "interrupted"
    assert row["finished_at"] is not None


async def test_the_sweep_goes_by_the_timeout_it_is_given(pool):
    ten_minutes = await _record_row(pool, "checked", "now() - interval '10 minutes'")
    twenty_minutes = await _record_row(pool, "checked", "now() - interval '20 minutes'")

    await store.sweep_interrupted(TIMEOUT_S)

    assert (await _row(pool, ten_minutes))["status"] == "checked"
    assert (await _row(pool, twenty_minutes))["status"] == "interrupted"


async def test_the_sweep_leaves_a_fresh_checked_row_alone(pool):
    row_id = await _record_row(pool, "checked", "now()")

    await store.sweep_interrupted(TIMEOUT_S)

    row = await _row(pool, row_id)
    assert (row["status"], row["finished_at"]) == ("checked", None)


@pytest.mark.parametrize("status", ["done", "failed", "held"])
async def test_the_sweep_leaves_an_old_row_that_is_not_checked_alone(pool, status):
    if status == "held":
        held = await store.hold(
            ToolContext("think", await _session(pool), "run-1", False),
            "send_email",
            EMAIL,
            classification("send_email"),
            PAUSE,
        )
        await pool.execute(
            f"UPDATE change_record SET at = {LONG_AGO} WHERE approval_id = $1", held.approval_id
        )
        before = await pool.fetchrow("SELECT * FROM change_record")
    else:
        row_id = await _record_row(pool, status)
        before = await pool.fetchrow("SELECT * FROM change_record WHERE id = $1", row_id)

    await store.sweep_interrupted(TIMEOUT_S)

    assert dict(await pool.fetchrow("SELECT * FROM change_record WHERE id = $1", before["id"])) == (
        dict(before)
    )
    assert before["status"] == status


async def _hold(pool, session_id: str, subject: str = "hi", actor: str = "think") -> str:
    held = await store.hold(
        ToolContext(actor, session_id, "run-1", False),
        "send_email",
        {**EMAIL, "subject": subject},
        classification("send_email"),
        PAUSE,
    )
    return held.approval_id


async def _status(pool, approval_id: str) -> str:
    return await pool.fetchval("SELECT status FROM approvals WHERE id = $1", uuid.UUID(approval_id))


async def _held_row(pool, approval_id: str):
    return await pool.fetchrow(
        "SELECT status, finished_at FROM change_record WHERE approval_id = $1 ORDER BY id LIMIT 1",
        approval_id,
    )


async def test_the_reaper_expires_a_lapsed_hold_and_closes_its_row(pool, monkeypatch):
    async def no_quiet_pass():
        return None

    monkeypatch.setattr(quiet, "alert_once", no_quiet_pass)
    session_id = await _session(pool)
    lapsed = await _hold(pool, session_id, "lapsed")
    waiting = await _hold(pool, session_id, "waiting")
    await pool.execute(
        "UPDATE approvals SET expires_at = now() - interval '1 hour' WHERE id = $1",
        uuid.UUID(lapsed),
    )

    await reaper.reap_once()

    assert await _status(pool, lapsed) == "expired"
    row = await _held_row(pool, lapsed)
    assert (row["status"], row["finished_at"] is not None) == ("expired", True)
    assert await _status(pool, waiting) == "pending"
    assert (await _held_row(pool, waiting))["status"] == "held"


@pytest.fixture
def gateway(monkeypatch):
    send = AsyncMock(return_value=_http(200, {"id": "ev-1"}))
    monkeypatch.setattr(tools, "_send_gateway_request", send)
    monkeypatch.setattr(tools, "get_client", lambda: AsyncMock())
    tools.clear_tool_cache()
    yield send
    tools.clear_tool_cache()


@pytest_asyncio.fixture
async def client(pool):
    app = FastAPI()
    app.include_router(approvals_router.router, prefix="/approvals")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


async def _stranded(pool, session_id: str, subject: str, *, age: str, consumed: bool = False):
    """An approved held action whose release died after settling its row, as `age` ago."""
    approval_id = await _hold(pool, session_id, subject, actor="automation")
    await pool.execute(
        "UPDATE approvals SET status = 'approved', decided_at = now(), created_at = now(),"
        f" consumed_at = {'now()' if consumed else 'NULL'} WHERE id = $1",
        uuid.UUID(approval_id),
    )
    await pool.execute(
        f"UPDATE approvals SET decided_at = {age}, created_at = {age} WHERE id = $1",
        uuid.UUID(approval_id),
    )
    await store.settle_held(approval_id, "released")
    return approval_id


async def test_recovery_puts_a_stranded_approval_back_to_pending_and_its_row_back_to_held(
    pool, gateway, client
):
    session_id = await _session(pool)
    stranded = await _stranded(pool, session_id, "stranded", age=LONG_AGO)
    consumed = await _stranded(pool, session_id, "consumed", age=LONG_AGO, consumed=True)
    inside_grace = await _stranded(pool, session_id, "fresh", age="now()")
    step = await approvals.create("agent_step", "go on?", "automation-run:x", {"run_id": "x"})
    await pool.execute(
        "UPDATE approvals SET status = 'approved', decided_at = now() - interval '1 hour'"
        " WHERE id = $1",
        step,
    )

    await approvals.recover_stranded(TIMEOUT_S)

    assert await _status(pool, stranded) == "pending"
    row = await _held_row(pool, stranded)
    assert (row["status"], row["finished_at"]) == ("held", None)
    for untouched in (consumed, inside_grace):
        assert await _status(pool, untouched) == "approved"
        assert (await _held_row(pool, untouched))["status"] == "released"
    assert await pool.fetchval("SELECT status FROM approvals WHERE id = $1", step) == "approved"

    response = await client.post(f"/approvals/{stranded}/approve")

    assert response.status_code == 200
    gateway.assert_awaited_once()
    row = await _held_row(pool, stranded)
    assert (await _status(pool, stranded), row["status"]) == ("approved", "released")
    again = await client.post(f"/approvals/{stranded}/approve")
    assert again.status_code == 409
    gateway.assert_awaited_once()


FILE = {"name": "n.md", "content": "x"}
SENSITIVE_OFF = ("create_file", FILE, {"sensitive": ("create_file",), "strict": False})
STRICT_OFF = ("create_file", FILE, {"sensitive": (), "strict": True})
READ_OFF = ("get_tasks", {"list_id": "l-1"}, {"sensitive": ("get_tasks",), "strict": False})
RELEASED_ALLOWED = {"sensitive": (), "strict": False}


def _settle_policy(monkeypatch, setup: dict) -> None:
    sensitive(monkeypatch, *setup["sensitive"])
    monkeypatch.setattr(settings, "autonomy_line_strict", setup["strict"])


@pytest.mark.parametrize(
    "held_under", [SENSITIVE_OFF, STRICT_OFF, READ_OFF], ids=lambda c: str(c[2])
)
async def test_a_release_the_policy_now_allows_consumes_its_approval_and_is_not_recovered(
    pool, gateway, client, monkeypatch, held_under
):
    tool, args, setup = held_under
    _settle_policy(monkeypatch, setup)
    session_id = await _session(pool)
    held = await tools.execute_tool(tool, args, ToolContext("think", session_id, "run-1", False))
    assert held.status == "held"
    approval_id = await pool.fetchval("SELECT id FROM approvals")
    _settle_policy(monkeypatch, RELEASED_ALLOWED)

    response = await client.post(f"/approvals/{approval_id}/approve")

    assert response.status_code == 200
    gateway.assert_awaited_once()
    consumed = "SELECT consumed_at FROM approvals WHERE id = $1"
    assert await pool.fetchval(consumed, approval_id) is not None

    await pool.execute(
        "UPDATE approvals SET decided_at = now() - interval '1 hour' WHERE id = $1", approval_id
    )
    await approvals.recover_stranded(TIMEOUT_S)

    assert await _status(pool, str(approval_id)) == "approved"
    assert (await _held_row(pool, str(approval_id)))["status"] == "released"
    again = await client.post(f"/approvals/{approval_id}/approve")
    assert again.status_code == 409
    gateway.assert_awaited_once()


async def test_a_parked_run_and_taint_reach_the_row_of_the_confirmed_action(pool, monkeypatch):
    session_id = uuid.UUID(await _session(pool))
    monkeypatch.setattr(
        tools,
        "_dispatch",
        AsyncMock(
            return_value=tools.ToolResult(
                content="restarted", status="success", error=None, duration_ms=1
            )
        ),
    )
    block = SimpleNamespace(name="restart_container", input={"vmid": 104})
    await loop._park_for_confirmation(pool, session_id, block, "console:desk", "r1", True)

    parked = await pool.fetchrow("SELECT run_id, tainted FROM pending_actions")
    assert (parked["run_id"], parked["tainted"]) == ("r1", True)

    reply = await loop._handle_pending_actions(pool, session_id, "yes", "console:desk")

    assert reply == "Confirmed. restarted"
    [row] = await pool.fetch("SELECT run_id, tainted, tool, status FROM change_record")
    assert (row["run_id"], row["tainted"], row["tool"]) == ("r1", True, "restart_container")
    assert row["status"] == "done"
    assert json.loads(await pool.fetchval("SELECT tool_input FROM pending_actions")) == {
        "vmid": 104
    }
