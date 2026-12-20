"""Release of an approved held action."""

import logging
import uuid
from typing import Any

from app.agent.context import ToolContext
from app.agent.tools import ToolResult, execute_tool, is_already_undone
from app.agents import approvals
from app.automations import store as run_store
from app.record import store as record_store

logger = logging.getLogger(__name__)


async def _recover(approval_id: str) -> None:
    """Return an approval whose release did not run to pending, so Pryce can approve it again."""
    if await approvals.reopen(uuid.UUID(approval_id)):
        await record_store.reopen_held(approval_id)


async def release(approval: dict[str, Any]) -> ToolResult | None:
    """Run an approved held action once through execute_tool; None if it was already released."""
    approval_id = str(approval["id"])
    p = approval["payload"]
    ctx = ToolContext(
        p["actor"],
        p["session_id"],
        p["run_id"],
        p["interactive"],
        approval=approval_id,
        tainted=p.get("tainted", False),
        releasing=True,
        undo_of=p.get("undo_of"),
    )
    try:
        if not await record_store.settle_held(approval_id, "released"):
            return None
    except Exception:
        logger.exception("release of approval %s failed", approval_id)
        await _recover(approval_id)
        raise
    result = await execute_tool(p["tool"], p["args"], ctx)
    if is_already_undone(result):
        await record_store.consume_approval(
            approval_id, p["tool"], p["args"], p["session_id"], p["actor"]
        )
        return result
    if not result.ran:
        await _recover(approval_id)
        return result
    if p["actor"] == "automation":
        await run_store.settle_held_run(p["session_id"])
    return result
