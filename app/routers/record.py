"""The change record's daily digest, and the verdict Pryce gives a line of it."""

import re
import uuid
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from app import spend_alert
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
