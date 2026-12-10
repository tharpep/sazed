"""The checks and records an automation's gateway call and its two outputs pass through."""

import logging
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from app import abilities, notices
from app.agent import tools
from app.agent.context import ToolContext
from app.config import settings
from app.http_client import get_client as get_http_client
from app.policy import GatewayWrite, decide
from app.record import store as record_store

logger = logging.getLogger(__name__)

GATEWAY_CALL = "gateway_call"
TAINTED_TAG = "tainted"


def context(run_id: Any, session_id: Any = None, tainted: bool = False) -> ToolContext:
    return ToolContext(
        "automation",
        None if session_id is None else str(session_id),
        str(run_id),
        False,
        tainted=tainted,
    )


async def gateway_call(
    action: dict[str, Any],
    run_id: Any,
    send: Callable[[dict[str, Any]], Awaitable[tuple[str, str]]],
) -> tuple[str, str]:
    """Check an automation's gateway call against the allowlist now and record a write."""
    method, path = action["method"], action["path"]
    decision = decide(GatewayWrite(method, path))
    if method == "GET":
        return await send(action)
    args = {"method": method, "path": path, "body": action.get("body")}
    ctx = context(run_id)
    row_id = await record_store.open_row(ctx, GATEWAY_CALL, args, None, decision)
    if decision.verdict != "allow":
        await record_store.close_row(row_id, "failed", decision.reason)
        raise RuntimeError(decision.reason)
    try:
        status, text = await send(action)
    except BaseException as e:
        await record_store.close_row(row_id, "failed", f"raised {type(e).__name__}")
        raise
    await record_store.close_row(row_id, "done", text)
    return status, text


async def _checked(
    tool: str,
    args: dict[str, Any],
    ctx: ToolContext,
    send: Callable[[dict[str, Any]], Awaitable[bool]],
) -> bool:
    """Check one output as a tool call, record it, and send it; True once it was delivered."""
    c = abilities.classification(tool)
    decision = tools.check_call(tool, args, ctx)
    if decision.verdict == "pause":
        await record_store.hold(ctx, tool, args, c, decision)
        return False
    row_id = await record_store.open_row(ctx, tool, args, c, decision)
    try:
        delivered = await send(args)
    except BaseException as e:
        await record_store.close_row(row_id, "failed", f"raised {type(e).__name__}")
        raise
    await record_store.close_row(row_id, "done" if delivered else "failed", None)
    return delivered


async def send_pushover(
    ctx: ToolContext, kind: notices.NoticeKind, title: str, body: str, refs: dict[str, str]
) -> bool:
    args = {"title": title, "message": body}
    if ctx.tainted:
        args = tools.downgrade_notification(args)

    async def send(sent: dict[str, Any]) -> bool:
        return await notices.notify_simple(kind, sent["title"], sent["message"], refs)

    return await _checked("send_notification", args, ctx, send)


async def write_journal(ctx: ToolContext, entry: dict[str, Any]) -> bool:
    if ctx.tainted:
        down = tools.downgrade_notification({"title": entry["title"], "message": entry["body"]})
        entry = {
            **entry,
            "title": down["title"],
            "body": down["message"],
            "tags": [*entry["tags"], TAINTED_TAG],
        }

    async def send(sent: dict[str, Any]) -> bool:
        try:
            resp = await get_http_client().post(
                f"{settings.gateway_url}/journal/entries",
                json=sent,
                headers={"X-API-Key": settings.gateway_api_key},
                timeout=30.0,
            )
        except httpx.HTTPError:
            logger.warning("Journal delivery failed", exc_info=True)
            return False
        return resp.is_success

    return await _checked("create_journal_entry", entry, ctx, send)
