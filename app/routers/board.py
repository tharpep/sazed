"""The board (plans/13): every card in one read, plus the projects and workstreams above them."""

import uuid
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.board import (
    actions,
    command,
    dispatch,
    live,
    looks,
    plan_map,
    plans,
    projects,
    results,
    service,
)
from app.dependencies import ShapeV2

router = APIRouter()

ProjectState = Literal["active", "paused", "done", "dropped"]
WorkstreamState = Literal["open", "done", "dropped"]


class ProjectCreate(BaseModel):
    slug: str = Field(..., pattern=r"^[a-z0-9][a-z0-9-]{1,40}$")
    title: str = Field(..., min_length=2, max_length=120)
    summary: str = Field("", max_length=400)
    state: ProjectState = "active"
    rank: int | None = Field(None, ge=1, le=999)
    repos: list[str] = Field(default_factory=list, max_length=10)
    plan: str | None = Field(None, max_length=200)


class ProjectUpdate(BaseModel):
    title: str | None = Field(None, min_length=2, max_length=120)
    summary: str | None = Field(None, max_length=400)
    state: ProjectState | None = None
    rank: int | None = Field(None, ge=1, le=999)
    repos: list[str] | None = Field(None, max_length=10)
    plan: str | None = Field(None, max_length=200)
    latest_update: str | None = Field(None, max_length=1200)
    note_seen: datetime | None = None


class WorkstreamCreate(BaseModel):
    title: str = Field(..., min_length=2, max_length=120)
    summary: str = Field("", max_length=400)
    position: int | None = Field(None, ge=1, le=999)
    state: WorkstreamState = "open"
    depends_on: list[uuid.UUID] = Field(default_factory=list, max_length=20)


class WorkstreamUpdate(BaseModel):
    title: str | None = Field(None, min_length=2, max_length=120)
    summary: str | None = Field(None, max_length=400)
    position: int | None = Field(None, ge=1, le=999)
    state: WorkstreamState | None = None
    depends_on: list[uuid.UUID] | None = Field(None, max_length=20)


def _fields(body: BaseModel) -> dict:
    fields = body.model_dump(exclude_none=True)
    if not fields:
        raise HTTPException(422, "Nothing to update")
    return fields


def _error(e: projects.ProjectError) -> HTTPException:
    missing = str(e).startswith("no ")
    return HTTPException(404 if missing else 422, str(e))


def stale_note(e: projects.StaleNote) -> JSONResponse:
    newer = {"detail": str(e), "latest_update": e.text, "latest_update_at": e.at}
    return JSONResponse(jsonable_encoder(newer), status_code=409)


@router.get("")
async def get_board():
    return await projects.board()


# Registered before /{card_id}, which would otherwise take these paths.
@router.get("/live")
async def get_live():
    return await live.summary()


@router.get("/projects")
async def list_projects(all: bool = Query(False, description="Include done and dropped")):
    return {"projects": await projects.list_projects(include_closed=all, with_moved=True)}


@router.post("/projects", status_code=201)
async def create_project(body: ProjectCreate):
    try:
        return await projects.create_project(**body.model_dump(exclude_none=True))
    except projects.ProjectError as e:
        raise HTTPException(409, str(e)) from e


@router.get("/projects/{slug}")
async def get_project(slug: str, v2: ShapeV2):
    found = await projects.get_project(slug)
    if found is None:
        raise HTTPException(404, "Project not found")
    return {**found, "dispatch_runs": await dispatch.runs_for_project(slug, v2)}


@router.patch("/projects/{slug}")
async def update_project(slug: str, body: ProjectUpdate):
    fields = body.model_dump(exclude_none=True, exclude={"note_seen"})
    if not fields:
        raise HTTPException(422, "Nothing to update")
    try:
        return await projects.update_project(slug, note_seen=body.note_seen, **fields)
    except projects.StaleNote as e:
        return stale_note(e)
    except projects.ProjectError as e:
        raise _error(e) from e


class Look(BaseModel):
    opened: str | None = Field(None, min_length=1, max_length=120, pattern=r"^[^\x00]*$")


@router.post("/projects/{slug}/look")
async def look_at_project(slug: str, body: Look | None = None):
    try:
        return {"moved": await looks.look(slug, body.opened if body else None)}
    except projects.ProjectError as e:
        raise _error(e) from e


class MapSave(BaseModel):
    map: Any
    expected_version: int = Field(..., ge=0, le=2**31 - 1)


@router.get("/projects/{slug}/map")
async def get_project_map(slug: str):
    try:
        return await projects.get_map(slug)
    except plan_map.MapError as e:
        raise HTTPException(e.status, str(e)) from e


@router.put("/projects/{slug}/map")
async def save_project_map(slug: str, body: MapSave):
    try:
        return await projects.save_map(slug, body.map, body.expected_version)
    except plan_map.MapError as e:
        raise HTTPException(e.status, str(e)) from e


@router.post("/projects/{slug}/workstreams", status_code=201)
async def create_workstream(slug: str, body: WorkstreamCreate):
    try:
        return await projects.create_workstream(slug, **body.model_dump(exclude_none=True))
    except projects.ProjectError as e:
        raise _error(e) from e


@router.patch("/workstreams/{ws_id}")
async def update_workstream(ws_id: uuid.UUID, body: WorkstreamUpdate):
    try:
        return await projects.update_workstream(ws_id, **_fields(body))
    except projects.ProjectError as e:
        raise _error(e) from e


PlanState = Literal["draft", "active", "done", "superseded"]
Author = Field(..., pattern=r"^(pryce|agent:[\w.:-]{1,60}|dispatch:[\w.:-]{1,60})$")


class PlanCreate(BaseModel):
    slug: str = Field(..., pattern=r"^[a-z0-9][a-z0-9-]{1,60}$")
    title: str = Field(..., min_length=2, max_length=160)
    body: str = Field(..., min_length=1, max_length=200_000)
    author: str = Author
    reason: str = Field(..., min_length=3, max_length=300)
    project: str | None = Field(None, max_length=60)
    workstream_id: uuid.UUID | None = None
    state: PlanState = "draft"


class PlanSave(BaseModel):
    body: str = Field(..., min_length=1, max_length=200_000)
    author: str = Author
    reason: str = Field(..., min_length=3, max_length=300)
    expected_version: int | None = Field(None, ge=1)


class MapPatch(BaseModel):
    ops: list[dict[str, Any]] = Field(..., max_length=100)
    author: str = Author
    reason: str = Field(..., min_length=3, max_length=300)
    expected_version: int | None = Field(None, ge=1)


class PlanUpdate(BaseModel):
    title: str | None = Field(None, min_length=2, max_length=160)
    state: PlanState | None = None
    project: str | None = Field(None, max_length=60)
    workstream_id: uuid.UUID | None = None


def _plan_error(e: plans.PlanError) -> HTTPException:
    text = str(e)
    if text.startswith("no "):
        return HTTPException(404, text)
    if "moved to" in text or "landed first" in text or "already exists" in text:
        return HTTPException(409, text)
    return HTTPException(422, text)


@router.get("/plans")
async def list_plans(project: str | None = None, state: PlanState | None = None):
    return {"plans": await plans.list_plans(project, state)}


@router.post("/plans", status_code=201)
async def create_plan(body: PlanCreate):
    try:
        return await plans.create(**body.model_dump())
    except plans.PlanError as e:
        raise _plan_error(e) from e


@router.get("/plans/{slug}")
async def get_plan(slug: str, version: int | None = Query(None, ge=1)):
    try:
        return await plans.read_plan(slug, version)
    except plans.PlanError as e:
        raise _plan_error(e) from e


@router.post("/plans/{slug}/versions", status_code=201)
async def save_plan(slug: str, body: PlanSave):
    try:
        return await plans.save(slug, **body.model_dump())
    except plans.PlanError as e:
        raise _plan_error(e) from e


@router.post("/plans/{slug}/map", status_code=201)
async def patch_plan_map(slug: str, body: MapPatch):
    try:
        return await plans.patch_map(slug, **body.model_dump())
    except plan_map.MapError as e:
        raise HTTPException(e.status, str(e)) from e


@router.get("/plans/{slug}/map")
async def get_plan_map(slug: str, version: int | None = Query(None, ge=1)):
    try:
        return await plans.get_map(slug, version)
    except plan_map.MapError as e:
        raise HTTPException(e.status, str(e)) from e


@router.get("/plans/{slug}/versions")
async def plan_versions(slug: str):
    try:
        return {"versions": await plans.versions(slug)}
    except plans.PlanError as e:
        raise _plan_error(e) from e


@router.get("/plans/{slug}/diff")
async def plan_diff(slug: str, a: int = Query(..., ge=1), b: int = Query(..., ge=1)):
    try:
        return await plans.diff(slug, a, b)
    except plans.PlanError as e:
        raise _plan_error(e) from e


@router.patch("/plans/{slug}")
async def update_plan(slug: str, body: PlanUpdate):
    fields = body.model_dump(exclude_unset=True)
    if not fields:
        raise HTTPException(422, "Nothing to update")
    try:
        return await plans.update(slug, **fields)
    except plans.PlanError as e:
        raise _plan_error(e) from e


@router.get("/command")
async def get_command():
    return await command.summary()


class CardAction(BaseModel):
    text: str = Field("", max_length=8000)


@router.post("/{card_id}/actions/{action}")
async def run_card_action(card_id: str, action: str, body: CardAction | None = None):
    kind, _, raw_id = card_id.partition(":")
    if kind == "job":
        job_id = raw_id
    else:
        found = await service.card(card_id)
        if found is None or not found["job_id"]:
            raise HTTPException(404, "No card with a job behind it")
        job_id = found["job_id"]
    try:
        job_uuid = uuid.UUID(job_id)
    except ValueError as e:
        raise HTTPException(404, "No such job") from e
    try:
        return await actions.run(job_uuid, action, (body or CardAction()).text)
    except actions.ActionError as e:
        raise HTTPException(409, str(e)) from e


@router.get("/{card_id}")
async def get_card(card_id: str):
    card = await service.card(card_id)
    if card is None:
        raise HTTPException(404, "Card not found")
    kind, _, raw_id = card_id.partition(":")
    card["result"] = await results.get(uuid.UUID(raw_id)) if kind == "item" else None
    return card
