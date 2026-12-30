"""The checks and records an automation's gateway call and its two outputs pass through."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from app import abilities, notices
from app.agent import tools
from app.agent.context import ToolContext
from app.automations.models import check_gateway_call
from app.config import settings
from app.http_client import get_client as get_http_client
from app.policy import Decision
from app.record import store as record_store

logger = logging.getLogger(__name__)

GATEWAY_CALL = "gateway_call"
GATEWAY_READ = "gateway_read"
TAINTED_TAG = "tainted"
_ALLOW = Decision("allow")


def context(run_id: Any, session_id: Any = None, tainted: bool = False) -> ToolContext:
    return ToolContext(
        "automation",
        None if session_id is None else str(session_id),
        str(run_id),
        False,
        tainted=tainted,
    )


async def _close_failed(row_id: int, error: BaseException) -> None:
    await asyncio.shield(record_store.close_row(row_id, "failed", f"raised {type(error).__name__}"))


async def gateway_call(
    action: dict[str, Any],
    run_id: Any,
    send: Callable[[dict[str, Any]], Awaitable[tuple[str, str]]],
) -> tuple[str, str]:
    """Check an automation's gateway call as the save did, record it, then send it."""
    method, path = action["method"], action["path"]
    try:
        check_gateway_call(method, path)
        decision = _ALLOW
    except ValueError as e:
        decision = Decision("block", str(e))
    args = {"method": method, "path": path, "body": action.get("body")}
    read = method == "GET" and decision.verdict == "allow"
    tool = GATEWAY_READ if read else GATEWAY_CALL
    row_id = await record_store.open_row(
        context(run_id), tool, args, abilities.classification(tool), decision
    )
    if decision.verdict != "allow":
        await record_store.close_row(row_id, "failed", decision.reason)
        raise RuntimeError(decision.reason)
    try:
        status, text = await send(action)
    except BaseException as e:
        await _close_failed(row_id, e)
        raise
    await record_store.close_row(row_id, "done", text)
    return status, text


async def _checked(
    tool: str,
    args: dict[str, Any],
    ctx: ToolContext,
    send: Callable[[dict[str, Any]], Awaitable[bool]],
    held_args: dict[str, Any] | None = None,
) -> str:
    """Check one output as a tool call, record it and send it: "sent", "held" or "failed"."""
    c = abilities.classification(tool)
    decision = tools.check_call(tool, args, ctx)
    if decision.verdict == "pause":
        await record_store.hold(ctx, tool, {**args, **(held_args or {})}, c, decision)
        return "held"
    row_id = await record_store.open_row(ctx, tool, args, c, decision)
    if decision.verdict != "allow":
        await record_store.close_row(row_id, "failed", decision.reason)
        return "failed"
    try:
        delivered = await send(args)
    except BaseException as e:
        await _close_failed(row_id, e)
        raise
    await record_store.close_row(row_id, "done" if delivered else "failed", None)
    return "sent" if delivered else "failed"


async def send_pushover(
    ctx: ToolContext, kind: notices.NoticeKind, title: str, body: str, refs: dict[str, str]
) -> str:
    args = {"title": title, "message": body}
    if ctx.tainted:
        args = tools.downgrade_notification(args)

    async def send(sent: dict[str, Any]) -> bool:
        return await notices.notify_simple(kind, sent["title"], sent["message"], refs)

    once_approved = "asked" if kind == "routine" else kind
    return await _checked(
        "send_notification", args, ctx, send, held_args={"kind": once_approved, "refs": refs}
    )


async def write_journal(ctx: ToolContext, entry: dict[str, Any]) -> str:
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
