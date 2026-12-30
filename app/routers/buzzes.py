"""Buzzes: whether a phone message may buzz, and the list the owner reads and corrects."""

import uuid
from collections.abc import Awaitable
from datetime import datetime
from typing import Any, Literal, Self

from fastapi import APIRouter, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from app.buzzes import rule, service
from app.buzzes.kinds import KINDS

router = APIRouter()


class NoticeIn(BaseModel):
    id: uuid.UUID | None = None
    kind: str
    subjects: list[str] = []
    level: int | None = None
    title: str
    message: str
    refs: dict[str, Any] = {}
    url: str | None = None


class Decided(BaseModel):
    id: uuid.UUID
    state: Literal["waiting", "buzzed", "held"]
    warn: bool


class ClearIn(BaseModel):
    kinds: list[str]
    subject: str


class Cleared(BaseModel):
    cleared: int


class Unsent(BaseModel):
    waiting: bool


class CorrectIn(BaseModel):
    state: Literal["waiting", "buzzed", "held"] | None = None


class KindChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    on: bool | None = None
    repeats: Literal["worse", "daily"] | None = None
    at_night: bool | None = None
    muted: Literal[True] | None = None

    @field_validator("muted", mode="before")
    @classmethod
    def _only_true(cls, value: Any) -> Any:
        if value is not True:
            raise ValueError("muted takes only true")
        return value

    @model_validator(mode="after")
    def _no_nulls(self) -> Self:
        if any(getattr(self, name) is None for name in self.model_fields_set):
            raise ValueError("a setting can't be null")
        return self


class BuzzOut(BaseModel):
    id: uuid.UUID
    at: datetime
    title: str
    why: str
    kind: str
    times: int
    state: Literal["waiting", "buzzed", "held"]
    open: str | None
    url: str | None
    message: str
    corrected: str | None
    can_correct: bool


class KindOut(BaseModel):
    id: str
    name: str
    group: Literal["needs", "broke", "date", "never"]
    on: bool
    when: str
    muted_at: datetime | None
    repeats: Literal["worse", "daily"] | None
    at_night: bool
    can_mute: bool


class Buzzes(BaseModel):
    quiet_until: str | None
    waiting: list[BuzzOut]
    buzzed: list[BuzzOut]
    held: list[BuzzOut]
    kinds: list[KindOut]


async def _found(work: Awaitable[Any]) -> Any:
    try:
        return await work
    except service.Unknown:
        raise HTTPException(404, "no such buzz") from None
    except service.Refused:
        raise HTTPException(409, "this can't be corrected or undone") from None


@router.get("", response_model=Buzzes)
async def list_buzzes() -> dict[str, Any]:
    return await service.week()


@router.post("/decide", response_model=Decided)
async def decide(body: NoticeIn) -> dict[str, Any]:
    notice = rule.Notice(body.subjects, body.level, body.title, body.message, body.refs, body.url)
    return await service.decide(body.kind, notice, body.id)


@router.post("/clear", response_model=Cleared)
async def clear(body: ClearIn) -> Cleared:
    return Cleared(cleared=await service.clear(body.kinds, body.subject))


@router.get("/{buzz_id}/go")
async def go(buzz_id: uuid.UUID, all: bool = False) -> RedirectResponse:
    return RedirectResponse(await _found(service.go(buzz_id, all)), status_code=302)


@router.post("/{buzz_id}/unsent", response_model=Unsent)
async def unsent(buzz_id: uuid.UUID) -> Unsent:
    return Unsent(waiting=await _found(service.unsent(buzz_id)))


@router.post("/{buzz_id}/opened", status_code=204)
async def opened(buzz_id: uuid.UUID) -> None:
    await _found(service.opened(buzz_id))


@router.post("/{buzz_id}/correct", response_model=Buzzes)
async def correct(buzz_id: uuid.UUID, body: CorrectIn | None = None) -> dict[str, Any]:
    await _found(service.correct(buzz_id, body and body.state))
    return await service.week()


@router.delete("/{buzz_id}/correct", response_model=Buzzes)
async def undo(buzz_id: uuid.UUID) -> dict[str, Any]:
    await _found(service.undo(buzz_id))
    return await service.week()


@router.patch("/kinds/{kind_id}", response_model=Buzzes)
async def change_kind(kind_id: str, body: KindChange) -> dict[str, Any]:
    if kind_id not in KINDS:
        raise HTTPException(404, "no such kind")
    if body.repeats and KINDS[kind_id].repeats is None:
        raise HTTPException(422, "this kind has no repeat rule")
    await service.change_kind(kind_id, body.model_dump(exclude_unset=True))
    return await service.week()
