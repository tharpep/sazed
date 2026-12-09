"""Release of an approved held action."""

from typing import Any

from app.agent.context import ToolContext
from app.agent.tools import ToolResult, execute_tool
from app.automations import store as run_store
from app.record import store as record_store


async def release(approval: dict[str, Any]) -> ToolResult | None:
    """Run an approved held action once through execute_tool; None if it was already released."""
    approval_id = str(approval["id"])
    if not await record_store.settle_held(approval_id, "released"):
        return None
    p = approval["payload"]
    ctx = ToolContext(
        p["actor"], p["session_id"], p["run_id"], p["interactive"], approval=approval_id
    )
    result = await execute_tool(p["tool"], p["args"], ctx)
    if p["actor"] == "automation":
        await run_store.settle_held_run(p["session_id"])
    return result
