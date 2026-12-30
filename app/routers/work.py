"""Start and finish a piece of board work, one call each, and resolve a short card id."""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path
from fastapi.responses import JSONResponse
from pydantic import BaseModel, BeforeValidator, Field, ValidationError, model_validator

from app.board import projects, work
from app.routers.backlog import SessionLink
from app.routers.board import stale_note

router = APIRouter()


def _bare(value: object) -> object:
    return value.removeprefix("item:") if isinstance(value, str) else value


CardId = Annotated[uuid.UUID, BeforeValidator(_bare)]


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

    @model_validator(mode="after")
    def _outcome_has_what_it_needs(self):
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
        )
    except projects.StaleNote as e:
        return stale_note(e)
    except work.WorkError as e:
        raise HTTPException(e.status, str(e)) from e
