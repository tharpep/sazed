"""Held actions on Postgres: hold, the atomic consume, settle, count, the run settle and expiry."""

import asyncio
import json
import uuid

import pytest

from app.abilities import classification
from app.agent.context import ToolContext
from app.agents import approvals
from app.automations import store as run_store
from app.policy import Decision
from app.record import store

pytestmark = pytest.mark.real_record

EMAIL = {"to": "a@example.com", "subject": "hi", "body": "hi"}
PAUSE = Decision("pause", "send_email needs confirmation")


async def _session(pool) -> str:
    session_id = uuid.uuid4()
    await pool.execute("INSERT INTO sessions (id) VALUES ($1)", session_id)
    return str(session_id)


def _ctx(session_id: str, actor: str = "think") -> ToolContext:
    return ToolContext(actor, session_id, "run-1", False)


async def _hold(pool, session_id: str, actor: str = "think", status: str = "pending") -> str:
    held = await store.hold(
        _ctx(session_id, actor), "send_email", EMAIL, classification("send_email"), PAUSE
    )
    if status != "pending":
        await pool.execute(
            "UPDATE approvals SET status = $2 WHERE id = $1", uuid.UUID(held), status
        )
    return held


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
    approval_id = await _hold(pool, await _session(pool), status="approved")

    assert await store.consume_approval(approval_id, "send_email", EMAIL, None) is True
    assert (await _approval(pool, approval_id))["consumed_at"] is not None
    assert await store.consume_approval(approval_id, "send_email", EMAIL, None) is False


async def test_two_consumes_at_once_let_exactly_one_through(pool):
    approval_id = await _hold(pool, await _session(pool), status="approved")

    results = await asyncio.gather(
        *[store.consume_approval(approval_id, "send_email", EMAIL, None) for _ in range(4)]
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
    await _hold(pool, first)
    await _hold(pool, first, status="approved")
    await _hold(pool, second)

    assert await store.held_count(first) == 2
    assert await store.held_count(second) == 1
    assert await store.held_count(str(uuid.uuid4())) == 0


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
