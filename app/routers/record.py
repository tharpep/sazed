"""The change record's daily digest, and the verdict or undo Pryce gives a line of it."""

import json
import re
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app import spend_alert
from app.agent.context import STOP_TOOL, TAKE_OFF_TOOL, UNDO_ONLY_TOOLS, ToolContext
from app.agent.tools import execute_tool, is_already_undone
from app.record import digest, store

router = APIRouter()

LINE_ID = re.compile(r"record:(?P<record>\d{1,18})|run:(?P<run>[0-9a-fA-F-]{36})")


class FineOut(BaseModel):
    id: str
    verdict: Literal["fine"]
    verdict_at: datetime
    changed: bool


@router.get("/digest", response_model=digest.Digest)
async def get_digest(days: int = Query(1, ge=1, le=7)) -> digest.Digest:
    tz = spend_alert.timezone()
    start, end = digest.window(datetime.now(UTC), days, tz)
    records = await store.digest_records(start, end)
    runs = await store.digest_runs(start, end)
    return digest.build(
        [dict(r) for r in records], [dict(r) for r in runs], start=start, end=end, timezone=tz.key
    )


def _parse(line_id: str) -> tuple[Literal["record", "run"], int | uuid.UUID]:
    found = LINE_ID.fullmatch(line_id)
    try:
        if found and found["record"]:
            return "record", int(found["record"])
        if found:
            return "run", uuid.UUID(found["run"])
    except ValueError:
        pass
    raise HTTPException(422, "a line id is record:<number> or run:<uuid>")


@router.post("/lines/{line_id}/fine", response_model=FineOut)
async def mark_fine(line_id: str) -> FineOut:
    kind, key = _parse(line_id)
    state, verdict_at = await store.mark_fine(kind, key)
    if state == "missing":
        raise HTTPException(404, "no such line")
    if state == "held":
        raise HTTPException(409, "this ask is waiting on you or its approved run has not finished")
    return FineOut(id=line_id, verdict="fine", verdict_at=verdict_at, changed=state == "marked")


_GATEWAY_REFUSAL = re.compile(r"Error (\d{3}): (.*)", re.DOTALL)
_MOVED = "the note has moved or is gone"


def _refusal(content: str, tool: str) -> HTTPException | None:
    """The answer for a vault refusal of an undo, from the tool's error text."""
    found = _GATEWAY_REFUSAL.fullmatch(content)
    if found is None:
        return None
    status, detail = int(found[1]), found[2]
    if status == 400:
        return HTTPException(422, detail)
    if tool == STOP_TOOL and status == 403:
        return HTTPException(409, "the list was already taken back or is gone")
    if tool == STOP_TOOL and status == 409 and "is taken now" in detail:
        return HTTPException(409, "a new note has the name of one that would come back")
    if tool == STOP_TOOL and status == 409:
        return HTTPException(409, "the list changed since, so it stays")
    if status == 403 or (status == 409 and "re-filed" in detail):
        return HTTPException(409, _MOVED)
    if status == 409 and "changed since" in detail:
        return HTTPException(409, "the note changed since it was filed")
    if status == 409 and "is taken now" in detail:
        return HTTPException(409, "the inbox name is taken now")
    if status == 409 and tool == TAKE_OFF_TOOL:
        return HTTPException(409, "the link can no longer be taken off its list")
    return None


def _stored_undo(raw: Any) -> dict[str, Any] | None:
    inverse = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(inverse, dict) or inverse.get("tool") not in UNDO_ONLY_TOOLS:
        return None
    return inverse if isinstance(inverse.get("args"), dict) else None


async def _already(row_id: int) -> HTTPException | None:
    live = await store.live_undo(row_id)
    if live is None:
        return None
    return HTTPException(409, "already undone" if live == "done" else "an undo is still running")


@router.post("/lines/{line_id}/undo", response_model=None)
async def undo_line(line_id: str) -> dict[str, Any] | JSONResponse:
    kind, key = _parse(line_id)
    row = await store.undo_target(key) if kind == "record" else None
    if row is None and kind == "record":
        raise HTTPException(404, "no such line")
    inverse = _stored_undo(row["undo"]) if row is not None and row["status"] == "done" else None
    if row is not None and row["status"] == "checked":
        raise HTTPException(409, "the filing is still running")
    if row is None or inverse is None:
        raise HTTPException(422, "this line has nothing to undo")
    if (taken := await _already(row["id"])) is not None:
        raise taken
    ctx = ToolContext(
        actor="console",
        session_id=None,
        run_id=f"undo:{row['id']}",
        interactive=True,
        undo_of=row["id"],
    )
    result = await execute_tool(inverse["tool"], inverse["args"], ctx)
    if result.status == "success":
        return json.loads(result.content)
    if result.status == "held":
        return JSONResponse({"approval_id": result.approval_id}, status_code=202)
    if is_already_undone(result):
        raise await _already(row["id"]) or HTTPException(409, "an undo is still running")
    if (refusal := _refusal(result.content, inverse["tool"])) is not None:
        raise refusal
    raise HTTPException(502, "the undo did not finish; check the note before trying again")
