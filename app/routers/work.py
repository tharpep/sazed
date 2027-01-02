"""Start and finish a piece of board work, keep its pictures, and resolve a short card id."""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Request, Response
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    BeforeValidator,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

from app.board import projects, results, work
from app.routers.backlog import SessionLink
from app.routers.board import stale_note

router = APIRouter()

PICTURE_LIMIT = 2 * 1024 * 1024
NO_NUL = r"^[^\x00]*$"


def _bare(value: object) -> object:
    return value.removeprefix("item:") if isinstance(value, str) else value


def _stripped(value: object) -> object:
    return (value.strip() or None) if isinstance(value, str) else value


def _image_type(data: bytes) -> str | None:
    """PNG, JPEG or WebP by the first bytes, else None."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


CardId = Annotated[uuid.UUID, BeforeValidator(_bare)]
Check = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160, pattern=NO_NUL)
]


class StartRequest(BaseModel):
    project: str | None = Field(None, min_length=1, max_length=60)
    repo: str | None = Field(None, min_length=1, max_length=200)
    card: CardId | None = None
    session: str | None = Field(None, min_length=1, max_length=80)
    branch: str | None = Field(None, min_length=1, max_length=255)
    take: bool = True
    take_over: bool = False

    @model_validator(mode="after")
    def _something_to_start(self):
        if not (self.project or self.repo or self.card):
            raise ValueError("start needs a project, a repo or a card")
        return self


class FinishRequest(BaseModel):
    card: CardId
    outcome: Literal["shipped", "in_review", "paused", "dropped"]
    pr: str | None = Field(None, max_length=300, description="PR URL, or owner/repo#number")
    note: str | None = Field(None, max_length=4000)
    project_note: str | None = Field(None, max_length=1200)
    note_seen: datetime | None = None
    session: str | None = Field(None, min_length=1, max_length=80)
    changed: Annotated[str | None, BeforeValidator(_stripped)] = Field(
        None, max_length=300, pattern=NO_NUL, description="One sentence on what changed"
    )
    checks: list[Check] | None = Field(None, max_length=3, description="What to check")

    @model_validator(mode="after")
    def _outcome_has_what_it_needs(self):
        if self.outcome in ("paused", "dropped") and (self.changed or self.checks):
            raise ValueError(f"{self.outcome} takes no changed or checks")
        if self.checks and not self.changed:
            raise ValueError("checks need changed in the same call")
        if self.outcome == "in_review" and not self.pr:
            raise ValueError("in_review needs pr")
        if self.outcome in ("paused", "dropped") and not (self.note or "").strip():
            raise ValueError(f"{self.outcome} needs a note")
        if self.pr:
            try:
                SessionLink(pr=self.pr)
            except ValidationError:
                raise ValueError("pr must be a GitHub PR URL or owner/repo#number") from None
        return self


@router.get("/ids/{short}")
async def resolve_id(short: str = Path(..., pattern=r"^[0-9a-f]{8}$")):
    found = await work.ids(short)
    if not found:
        raise HTTPException(404, f"No card id starts with {short}")
    if len(found) > 1:
        detail = f"Several card ids start with {short}; use a full one"
        return JSONResponse({"detail": detail, "candidates": found}, status_code=409)
    return {"id": found[0]["id"]}


@router.post("/start")
async def start(body: StartRequest):
    try:
        return await work.start(**body.model_dump())
    except work.WorkError as e:
        raise HTTPException(e.status, str(e)) from e


@router.post("/finish")
async def finish(body: FinishRequest):
    link = SessionLink(pr=body.pr).columns() if body.pr else {}
    try:
        return await work.finish(
            body.card,
            outcome=body.outcome,
            link=link,
            note=body.note,
            project_note=body.project_note,
            note_seen=body.note_seen,
            session=body.session,
            changed=body.changed,
            checks=body.checks,
        )
    except projects.StaleNote as e:
        return stale_note(e)
    except work.WorkError as e:
        raise HTTPException(e.status, str(e)) from e


@router.put("/{card}/pictures/{when}")
async def put_picture(card: CardId, when: results.When, request: Request):
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > PICTURE_LIMIT:
            raise HTTPException(413, "A picture is at most 2 MB")
    if not data:
        raise HTTPException(422, "The body is empty; send the picture file as the body")
    if not _image_type(data):
        raise HTTPException(415, "A picture is a PNG, JPEG or WebP file")
    result = await results.put_picture(card, when, bytes(data))
    if result is None:
        raise HTTPException(404, f"no card item:{card}")
    return result


@router.get("/{card}/pictures/{when}")
async def get_picture(card: CardId, when: results.When):
    data = await results.picture(card, when)
    if data is None:
        raise HTTPException(404, f"no {when} picture for item:{card}")
    return Response(
        data,
        media_type=_image_type(data),
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=31536000, immutable",
        },
    )
