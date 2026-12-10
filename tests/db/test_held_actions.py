"""Held actions on Postgres: hold, the atomic consume, settle, count, the run settle and expiry."""

import asyncio
import json
import re
import uuid
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from app.abilities import classification
from app.agent import tools
from app.agent.context import ToolContext
from app.agents import approvals
from app.automations import runner
from app.automations import store as run_store
from app.config import settings
from app.notes import service
from app.policy import Decision
from app.record import store
from app.routers import approvals as approvals_router
from tests import notes_vault
from tests.test_change_record import _http

pytestmark = pytest.mark.real_record

EMAIL = {"to": "a@example.com", "subject": "hi", "body": "hi"}
FILE = {"name": "n.md", "content": "x"}
PAUSE = Decision("pause", "send_email needs confirmation")


async def _session(pool) -> str:
    session_id = uuid.uuid4()
    await pool.execute("INSERT INTO sessions (id) VALUES ($1)", session_id)
    return str(session_id)


def _ctx(session_id: str, actor: str = "think") -> ToolContext:
    return ToolContext(actor, session_id, "run-1", False)


async def _hold(
    pool, session_id: str, actor: str = "think", status: str = "pending", args=EMAIL
) -> str:
    held = await store.hold(
        _ctx(session_id, actor), "send_email", args, classification("send_email"), PAUSE
    )
    if status != "pending":
        await pool.execute(
            "UPDATE approvals SET status = $2 WHERE id = $1", uuid.UUID(held.approval_id), status
        )
    return held.approval_id


async def _approval(pool, approval_id: str):
    return await pool.fetchrow("SELECT * FROM approvals WHERE id = $1", uuid.UUID(approval_id))


async def _records(pool, approval_id: str) -> list:
    return await pool.fetch(
        "SELECT * FROM change_record WHERE approval_id = $1 ORDER BY id", approval_id
    )


async def test_hold_writes_a_pending_held_action_and_a_held_row(pool):
    session_id = await _session(pool)

    approval_id = await _hold(pool, session_id)

    approval = await _approval(pool, approval_id)
    assert (approval["kind"], approval["status"], approval["consumed_at"]) == (
        "held_action",
        "pending",
        None,
    )
    assert approval["title"] == "think wants to run send_email"
    assert approval["requested_by"] == f"think:{session_id}"
    assert json.loads(approval["payload"]) == store.held_payload(
        _ctx(session_id), "send_email", EMAIL, PAUSE
    )
    [row] = await _records(pool, approval_id)
    assert (row["status"], row["decision"], row["reason"]) == (
        "held",
        "pause",
        "send_email needs confirmation",
    )
    assert (row["actor"], row["tool"], str(row["session_id"])) == (
        "think",
        "send_email",
        session_id,
    )
    assert (row["class"], row["outward"], row["finished_at"]) == ("irreversible", True, None)


async def test_a_failed_held_row_leaves_no_approval_behind(pool):
    with pytest.raises(Exception):
        await store.hold(_ctx("not-a-uuid"), "send_email", EMAIL, None, PAUSE)

    assert await pool.fetchval("SELECT count(*) FROM approvals") == 0


async def test_consume_approval_uses_an_approved_held_action_once(pool):
    session_id = await _session(pool)
    approval_id = await _hold(pool, session_id, status="approved")

    assert await store.consume_approval(approval_id, "send_email", EMAIL, session_id, "think")
    assert (await _approval(pool, approval_id))["consumed_at"] is not None
    assert not await store.consume_approval(approval_id, "send_email", EMAIL, session_id, "think")


async def test_two_consumes_at_once_let_exactly_one_through(pool):
    session_id = await _session(pool)
    approval_id = await _hold(pool, session_id, status="approved")

    results = await asyncio.gather(
        *[
            store.consume_approval(approval_id, "send_email", EMAIL, session_id, "think")
            for _ in range(4)
        ]
    )

    assert sorted(results) == [False, False, False, True]


@pytest.mark.parametrize("status", ["pending", "denied", "expired"])
async def test_consume_approval_refuses_an_approval_that_is_not_approved(pool, status):
    approval_id = await _hold(pool, await _session(pool), status=status)

    assert await store.consume_approval(approval_id, "send_email", EMAIL, None) is False
    assert (await _approval(pool, approval_id))["consumed_at"] is None


@pytest.mark.parametrize(
    ("tool", "args"),
    [("delete_file", EMAIL), ("send_email", {**EMAIL, "to": "b@example.com"})],
    ids=["tool", "args"],
)
async def test_consume_approval_refuses_another_call_and_consumes_nothing(pool, tool, args):
    approval_id = await _hold(pool, await _session(pool), status="approved")

    assert await store.consume_approval(approval_id, tool, args, None) is False
    assert (await _approval(pool, approval_id))["consumed_at"] is None


async def test_consume_approval_refuses_an_id_that_is_not_a_uuid_or_unknown(pool):
    assert await store.consume_approval("42", "send_email", EMAIL, None) is False
    assert await store.consume_approval(str(uuid.uuid4()), "send_email", EMAIL, None) is False


async def _pending(pool, session_id: str, status: str = "confirmed", args: str | None = None):
    return await pool.fetchval(
        "INSERT INTO pending_actions (session_id, tool_name, tool_input, status)"
        " VALUES ($1::uuid, 'restart_container', $2::jsonb, $3) RETURNING id",
        session_id,
        args or json.dumps({"vmid": 104}),
        status,
    )


async def test_consume_approval_uses_a_confirmed_pending_action_once(pool):
    session_id = await _session(pool)
    pending_id = str(await _pending(pool, session_id))
    args = {"vmid": 104}

    assert await store.consume_approval(pending_id, "restart_container", args, session_id) is True
    consumed = await pool.fetchval(
        "SELECT consumed_at FROM pending_actions WHERE id = $1", uuid.UUID(pending_id)
    )
    assert consumed is not None
    assert await store.consume_approval(pending_id, "restart_container", args, session_id) is False


async def test_a_pending_action_matches_its_arguments_whatever_their_key_order(pool):
    session_id = await _session(pool)
    pending_id = str(await _pending(pool, session_id, args='{"b": 1, "a": 2}'))

    assert await store.consume_approval(
        pending_id, "restart_container", {"a": 2, "b": 1}, session_id
    )


@pytest.mark.parametrize("case", ["tool", "args", "session", "unconfirmed"])
async def test_consume_approval_refuses_a_pending_action_that_does_not_match(pool, case):
    session_id = await _session(pool)
    other = await _session(pool)
    pending_id = str(
        await _pending(pool, session_id, status="pending" if case == "unconfirmed" else "confirmed")
    )
    tool, args, asked_from = {
        "tool": ("start_container", {"vmid": 104}, session_id),
        "args": ("restart_container", {"vmid": 105}, session_id),
        "session": ("restart_container", {"vmid": 104}, other),
        "unconfirmed": ("restart_container", {"vmid": 104}, session_id),
    }[case]

    assert await store.consume_approval(pending_id, tool, args, asked_from) is False
    consumed = await pool.fetchval(
        "SELECT consumed_at FROM pending_actions WHERE id = $1", uuid.UUID(pending_id)
    )
    assert consumed is None


async def test_settle_held_ends_only_the_held_row_and_only_once(pool):
    approval_id = await _hold(pool, await _session(pool), status="approved")
    ctx = ToolContext("think", None, "run-1", False, approval=approval_id)
    release_row = await store.open_row(ctx, "send_email", EMAIL, None, PAUSE)

    assert await store.settle_held(approval_id, "released") is True
    assert await store.settle_held(approval_id, "released") is False

    held, release = await _records(pool, approval_id)
    assert (held["status"], held["finished_at"] is not None) == ("released", True)
    assert (release["id"], release["status"]) == (release_row, "checked")


async def test_settle_held_is_false_for_an_unknown_approval(pool):
    assert await store.settle_held(str(uuid.uuid4()), "denied") is False


async def test_held_count_counts_the_pending_held_actions_of_one_session(pool):
    first, second = await _session(pool), await _session(pool)
    await _hold(pool, first)
    await _hold(pool, first, args={**EMAIL, "subject": "another"})
    await _hold(pool, first, status="approved", args={**EMAIL, "subject": "a third"})
    await _hold(pool, second)

    assert await store.held_count(first) == 2
    assert await store.held_count(second) == 1
    assert await store.held_count(str(uuid.uuid4())) == 0


async def test_held_tools_names_the_pending_tools_of_one_session_in_order(pool):
    session_id, other = await _session(pool), await _session(pool)
    ctx, c = _ctx(session_id), classification("create_issue")
    await store.hold(ctx, "send_email", EMAIL, classification("send_email"), PAUSE)
    await store.hold(ctx, "create_issue", {"title": "a"}, c, PAUSE)
    await store.hold(ctx, "create_issue", {"title": "b"}, c, PAUSE)
    await _hold(pool, session_id, status="approved", args={**EMAIL, "subject": "done"})
    await _hold(pool, other)

    assert await store.held_tools(session_id) == ["send_email", "create_issue"]
    assert await store.held_tools(str(uuid.uuid4())) == []


async def _run(pool, session_id: str, status: str = "needs_approval") -> uuid.UUID:
    automation = await pool.fetchval(
        "INSERT INTO automations (name, trigger, action)"
        " VALUES ('a', '{}'::jsonb, '{}'::jsonb) RETURNING id"
    )
    return await pool.fetchval(
        "INSERT INTO automation_runs (automation_id, triggered_by, status, session_id)"
        " VALUES ($1, 'manual', $2, $3::uuid) RETURNING id",
        automation,
        status,
        session_id,
    )


async def _run_state(pool, run_id: uuid.UUID) -> tuple:
    row = await pool.fetchrow(
        "SELECT status, finished_at FROM automation_runs WHERE id = $1", run_id
    )
    return row["status"], row["finished_at"] is not None


async def test_a_run_with_a_held_action_still_waiting_stays_needs_approval(pool):
    session_id = await _session(pool)
    run_id = await _run(pool, session_id)
    await _hold(pool, session_id, "automation", status="approved")
    await _hold(pool, session_id, "automation")

    await run_store.settle_held_run(session_id)

    assert await _run_state(pool, run_id) == ("needs_approval", False)


async def test_a_run_ends_success_once_nothing_waits_and_one_was_approved(pool):
    session_id = await _session(pool)
    run_id = await _run(pool, session_id)
    await _hold(pool, session_id, "automation", status="approved")
    await _hold(pool, session_id, "automation", status="denied")

    await run_store.settle_held_run(session_id)

    assert await _run_state(pool, run_id) == ("success", True)


@pytest.mark.parametrize("status", ["denied", "expired"])
async def test_a_run_ends_skipped_when_nothing_was_approved(pool, status):
    session_id = await _session(pool)
    run_id = await _run(pool, session_id)
    await _hold(pool, session_id, "automation", status=status)

    await run_store.settle_held_run(session_id)

    assert await _run_state(pool, run_id) == ("skipped", True)


async def test_settling_a_run_leaves_other_sessions_and_other_statuses_alone(pool):
    session_id, other = await _session(pool), await _session(pool)
    mine = await _run(pool, session_id)
    elsewhere = await _run(pool, other)
    errored = await _run(pool, session_id, status="error")
    await _hold(pool, session_id, "automation", status="denied")
    await _hold(pool, other, "automation")

    await run_store.settle_held_run(session_id)

    assert await _run_state(pool, mine) == ("skipped", True)
    assert await _run_state(pool, elsewhere) == ("needs_approval", False)
    assert await _run_state(pool, errored) == ("error", False)


async def _lapse(pool, approval_id: str) -> None:
    await pool.execute(
        "UPDATE approvals SET expires_at = now() - interval '1 hour' WHERE id = $1",
        uuid.UUID(approval_id),
    )


async def test_expiry_records_a_held_action_as_expired_and_settles_its_run(pool):
    session_id = await _session(pool)
    run_id = await _run(pool, session_id)
    approval_id = await _hold(pool, session_id, "automation")
    await _lapse(pool, approval_id)

    await approvals.expire_old()

    assert (await _approval(pool, approval_id))["status"] == "expired"
    [row] = await _records(pool, approval_id)
    assert (row["status"], row["finished_at"] is not None) == ("expired", True)
    assert await _run_state(pool, run_id) == ("skipped", True)


async def test_expiry_leaves_an_agent_step_without_a_record(pool):
    step = await approvals.create("agent_step", "go on?", "automation-run:x", {"run_id": "x"})
    await pool.execute(
        "UPDATE approvals SET expires_at = now() - interval '1 hour' WHERE id = $1", step
    )

    await approvals.expire_old()

    assert (await pool.fetchval("SELECT status FROM approvals WHERE id = $1", step)) == "expired"
    assert await pool.fetchval("SELECT count(*) FROM change_record") == 0


@pytest.fixture
def gateway(monkeypatch):
    send = AsyncMock(return_value=_http(200, {"id": "ev-1"}))
    monkeypatch.setattr(tools, "_send_gateway_request", send)
    monkeypatch.setattr(tools, "get_client", lambda: AsyncMock())
    tools.clear_tool_cache()
    yield send
    tools.clear_tool_cache()


@pytest.fixture
def strict_line(monkeypatch):
    """With the strict flag on, think's create_file is a pause: the held call a think test needs."""
    monkeypatch.setattr(settings, "autonomy_line_strict", True)


@pytest_asyncio.fixture
async def client(pool):
    app = FastAPI()
    app.include_router(approvals_router.router, prefix="/approvals")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


async def _held_by_the_tool(
    pool, session_id: str, actor: str = "automation", args=EMAIL, tool: str = "send_email"
) -> str:
    ctx = ToolContext(
        actor, session_id, None if actor == "automation" else "run-1", actor != "think"
    )
    result = await tools.execute_tool(tool, args, ctx)
    assert result.status == "held", result.content
    return re.search(r"approval ([0-9a-f-]{36})", result.content).group(1)


async def _outcome(pool, approval_id: str) -> tuple:
    """The approval's status, then the held row's status and whether it has finished."""
    status = await pool.fetchval(
        "SELECT status FROM approvals WHERE id = $1", uuid.UUID(approval_id)
    )
    held = await pool.fetchrow(
        "SELECT status, finished_at FROM change_record WHERE approval_id = $1 ORDER BY id LIMIT 1",
        approval_id,
    )
    return status, held["status"], held["finished_at"] is not None


def _break(m, case: str) -> None:
    if case == "consume refused":
        m.setattr(store, "consume_approval", AsyncMock(return_value=False))
    elif case == "consume raises":
        m.setattr(store, "consume_approval", AsyncMock(side_effect=RuntimeError("db down")))
    elif case == "open_row fails":
        m.setattr(store, "open_row", AsyncMock(side_effect=RuntimeError("db down")))
    elif case == "blocked":
        m.setattr(tools, "check_call", lambda name, args, ctx: Decision("block", "x"))
    else:
        m.setattr(store, "settle_held", AsyncMock(side_effect=RuntimeError("db down")))


@pytest.mark.parametrize(
    "case",
    ["consume refused", "consume raises", "open_row fails", "blocked", "settle_held raises"],
)
async def test_an_approve_whose_release_is_refused_leaves_the_action_waiting_and_retryable(
    pool, client, gateway, monkeypatch, case
):
    session_id = await _session(pool)
    run_id = await _run(pool, session_id)
    approval_id = await _held_by_the_tool(pool, session_id)

    with monkeypatch.context() as m:
        _break(m, case)
        await client.post(f"/approvals/{approval_id}/approve")

    assert await _outcome(pool, approval_id) == ("pending", "held", False)
    assert await _run_state(pool, run_id) == ("needs_approval", False)
    gateway.assert_not_awaited()

    retry = await client.post(f"/approvals/{approval_id}/approve")

    assert retry.status_code == 200
    gateway.assert_awaited_once()
    assert await _outcome(pool, approval_id) == ("approved", "released", True)
    assert await _run_state(pool, run_id) == ("success", True)


@pytest.mark.parametrize(
    "extra",
    [{"n": 1e16}, {"x": -0.0}, {"s": "a\x00b"}],
    ids=["big float", "negative zero", "nul"],
)
async def test_a_held_action_whose_args_change_in_jsonb_still_releases(
    strict_line, pool, client, gateway, extra
):
    session_id = await _session(pool)
    approval_id = await _held_by_the_tool(
        pool, session_id, "think", {**FILE, **extra}, "create_file"
    )

    response = await client.post(f"/approvals/{approval_id}/approve")

    assert response.status_code == 200
    assert response.json()["released"]["status"] == "success"
    gateway.assert_awaited_once()
    assert await _outcome(pool, approval_id) == ("approved", "released", True)


async def test_a_run_approved_before_its_runner_records_needs_approval_ends_success(
    pool, monkeypatch
):
    session_id = await _session(pool)
    automation = {
        "id": await pool.fetchval(
            "INSERT INTO automations (name, trigger, action) VALUES ('a', '{}'::jsonb, '{}'::jsonb)"
            " RETURNING id"
        ),
        "name": "a",
        "outputs": {},
        "trigger": {},
        "action": {"type": "sazed_prompt", "prompt": "go"},
    }
    run_id = await run_store.start_run(automation["id"], "manual")

    async def prompt(automation):
        await store.hold(
            ToolContext("automation", session_id, None, True),
            "send_email",
            EMAIL,
            classification("send_email"),
            PAUSE,
        )
        return "needs_approval", "held", uuid.UUID(session_id)

    async def deliver(*args, **kwargs):
        approval_id = await pool.fetchval("SELECT id FROM approvals")
        await pool.execute("UPDATE approvals SET status = 'approved' WHERE id = $1", approval_id)
        await store.settle_held(str(approval_id), "released")
        await run_store.settle_held_run(session_id)
        return []

    async def alert(*args, **kwargs):
        return True

    monkeypatch.setattr(runner, "_run_prompt", prompt)
    monkeypatch.setattr(runner, "_deliver", deliver)
    monkeypatch.setattr(runner, "_alert", alert)

    await runner._execute(automation, run_id)

    row = await pool.fetchrow(
        "SELECT status, finished_at FROM automation_runs WHERE id = $1", run_id
    )
    assert (row["status"], row["finished_at"] is not None) == ("success", True)


@pytest.mark.parametrize("case", ["session", "actor"])
async def test_consume_approval_refuses_a_call_from_another_session_or_actor(
    strict_line, pool, gateway, case
):
    session_id = await _session(pool)
    approval_id = await _held_by_the_tool(pool, session_id, "think", FILE, "create_file")
    await pool.execute(
        "UPDATE approvals SET status = 'approved' WHERE id = $1", uuid.UUID(approval_id)
    )
    asker = {
        "session": ToolContext("think", await _session(pool), "run-1", False, approval=approval_id),
        "actor": ToolContext("automation", session_id, None, True, approval=approval_id),
    }[case]

    result = await tools.execute_tool("create_file", FILE, asker)

    assert result.status == "error" and result.content.startswith("Not run")
    gateway.assert_not_awaited()
    assert (await _approval(pool, approval_id))["consumed_at"] is None


async def test_consume_approval_accepts_the_session_and_actor_that_were_held(
    strict_line, pool, gateway
):
    session_id = await _session(pool)
    approval_id = await _held_by_the_tool(pool, session_id, "think", FILE, "create_file")
    await pool.execute(
        "UPDATE approvals SET status = 'approved' WHERE id = $1", uuid.UUID(approval_id)
    )
    asker = ToolContext("think", session_id, "run-1", False, approval=approval_id)

    result = await tools.execute_tool("create_file", FILE, asker)

    assert result.status == "success"
    assert (await _approval(pool, approval_id))["consumed_at"] is not None


async def test_a_repeated_hold_reuses_the_pending_approval(pool, gateway):
    session_id = await _session(pool)

    first = await _held_by_the_tool(pool, session_id)
    second = await _held_by_the_tool(pool, session_id)

    assert first == second
    assert await pool.fetchval("SELECT count(*) FROM approvals") == 1
    assert await store.held_count(session_id) == 1


async def test_a_hold_is_new_for_other_args_another_session_or_a_decided_approval(pool, gateway):
    session_id = await _session(pool)
    first = await _held_by_the_tool(pool, session_id)

    other_args = await _held_by_the_tool(pool, session_id, args={**EMAIL, "to": "b@example.com"})
    other_session = await _held_by_the_tool(pool, await _session(pool))
    await pool.execute("UPDATE approvals SET status = 'denied' WHERE id = $1", uuid.UUID(first))
    after_decided = await _held_by_the_tool(pool, session_id)

    assert len({first, other_args, other_session, after_decided}) == 4


async def test_a_twin_hold_is_not_new(pool):
    session_id = await _session(pool)
    ctx, c = _ctx(session_id), classification("send_email")

    first = await store.hold(ctx, "send_email", EMAIL, c, PAUSE)
    twin = await store.hold(ctx, "send_email", EMAIL, c, PAUSE)

    assert (first.is_new, twin.is_new) == (True, False)
    assert twin.approval_id == first.approval_id


async def test_two_identical_holds_at_once_make_one_approval_and_one_new(pool):
    session_id = await _session(pool)
    ctx, c = _ctx(session_id), classification("send_email")

    first, second = await asyncio.gather(
        store.hold(ctx, "send_email", EMAIL, c, PAUSE),
        store.hold(ctx, "send_email", EMAIL, c, PAUSE),
    )

    assert sorted([first.is_new, second.is_new]) == [False, True]
    assert first.approval_id == second.approval_id
    assert await pool.fetchval("SELECT count(*) FROM approvals") == 1
    assert await pool.fetchval("SELECT count(*) FROM change_record") == 1


async def test_the_pending_list_carries_a_held_actions_tool_actor_reason_and_args(pool, client):
    session_id = await _session(pool)
    approval_id = await _hold(pool, session_id)
    step = await approvals.create("agent_step", "go on?", "automation-run:x", {"run_id": "x"})

    listed = (await client.get("/approvals?status=pending")).json()["approvals"]

    held = next(a for a in listed if a["id"] == approval_id)
    assert (held["tool"], held["actor"], held["reason"], held["args"]) == (
        "send_email",
        "think",
        "send_email needs confirmation",
        EMAIL,
    )
    assert held["created_at"] and held["expires_at"]
    assert "payload" not in held
    other = next(a for a in listed if a["id"] == str(step))
    assert not {"tool", "actor", "reason", "args", "payload"} & other.keys()


FILING_PAUSE = Decision("pause", "vault_file_note is reversible and autonomy_line_strict is on")


async def _hold_filing(ctx: ToolContext, path: str, topic: str):
    args = {**notes_vault.FILE_BODY, "path": path, "topic": topic}
    c = classification(service.FILING_TOOL)
    return await store.hold(ctx, service.FILING_TOOL, args, c, FILING_PAUSE)


@pytest.mark.parametrize("with_session", [False, True], ids=["no-session", "session"])
async def test_a_filing_held_twice_for_one_path_keeps_one_approval(pool, with_session):
    """Dedupe is on the tool and args.path, so a new topic for a held note adds nothing."""
    session_id = await _session(pool) if with_session else None
    ctx = ToolContext("automation", session_id, None, False)

    first = await _hold_filing(ctx, "inbox/a.md", "Homelab")
    second = await _hold_filing(ctx, "inbox/a.md", "Recipes")
    other = await _hold_filing(ctx, "inbox/b.md", "Homelab")

    assert (first.is_new, second.is_new, other.is_new) == (True, False, True)
    assert second.approval_id == first.approval_id
    assert other.approval_id != first.approval_id
    assert await pool.fetchval("SELECT count(*) FROM approvals") == 2
    assert await pool.fetchval("SELECT count(*) FROM change_record WHERE status = 'held'") == 2


async def test_held_filing_names_the_pending_approval_for_a_path(pool):
    """store.held_filing(path) is the pending approval id for that path's filing, else None."""
    ctx = ToolContext("automation", None, None, False)
    held = await _hold_filing(ctx, "inbox/a.md", "Homelab")

    assert await store.held_filing("inbox/a.md") == held.approval_id
    assert await store.held_filing("inbox/b.md") is None

    await pool.execute(
        "UPDATE approvals SET status = 'approved' WHERE id = $1", uuid.UUID(held.approval_id)
    )
    assert await store.held_filing("inbox/a.md") is None
