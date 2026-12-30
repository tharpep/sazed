"""Routines: things done again and again, counted from the last time or on fixed days."""

import uuid
from collections.abc import Callable
from datetime import date
from typing import Annotated, Literal, Self

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.routines import dates, store
from app.routines.dates import Counted, Rhythm, Routine

router = APIRouter()

Day = Annotated[date, Field(ge=date(1900, 1, 1), le=date(2200, 1, 1))]
Title = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=200, pattern=r"^[^\x00]*$"),
]


class RoutineIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    day: Day
    title: Title
    rhythm: Rhythm
    last_done: Day | None = None
    rev: int | None = None

    @model_validator(mode="after")
    def _past(self) -> Self:
        if self.last_done and self.last_done > self.day:
            raise ValueError("last_done must not be after day")
        return self


class Tap(BaseModel):
    """`rev` and `next` are what the device showed, so a tap on an old screen changes nothing."""

    model_config = ConfigDict(extra="forbid")
    day: Day
    rev: int
    next: Day


class Later(Tap):
    on: Day

    @model_validator(mode="after")
    def _ahead(self) -> Self:
        if self.on <= self.day:
            raise ValueError("on must be after day")
        return self


class Undo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    day: Day
    rev: int


class RoutineOut(BaseModel):
    id: uuid.UUID
    title: str
    rhythm: Rhythm
    last_done: date | None
    next: date
    gaps: list[int]
    ticked_today: bool
    rev: int


class Routines(BaseModel):
    routines: list[RoutineOut]


async def _listed(day: date) -> Routines:
    found = [(key, dates.caught_up(r, day)) for key, r in await store.running()]
    return Routines(
        routines=[
            RoutineOut(
                id=key,
                title=r.title,
                rhythm=r.rhythm,
                last_done=r.last_done,
                next=r.next,
                gaps=r.gaps,
                ticked_today=dates.ticked_today(r, day),
                rev=r.rev,
            )
            for key, r in found
        ]
    )


def _shown(old: Routine | None, rev: int) -> Routine:
    if old is None:
        raise HTTPException(404, "no such routine")
    if old.rev != rev:
        raise HTTPException(409, "this routine changed since it was shown")
    return old


async def _tap(routine_id: uuid.UUID, body: Tap, act: Callable[[Routine], Routine]) -> Routines:
    def to(old: Routine | None) -> Routine:
        shown = dates.caught_up(_shown(old, body.rev), body.day)
        if shown.stopped or shown.next != body.next:
            raise HTTPException(409, "this routine changed since it was shown")
        return act(shown)

    await store.change(routine_id, to)
    return await _listed(body.day)


@router.get("", response_model=Routines)
async def list_routines(day: Annotated[Day, Query()]) -> Routines:
    return await _listed(day)


@router.put("/{routine_id}", response_model=Routines)
async def save_routine(routine_id: uuid.UUID, body: RoutineIn) -> Routines:
    def to(old: Routine | None) -> Routine:
        if old or body.rev is not None:
            old = _shown(old, body.rev if body.rev is not None else 1)
            if old.stopped:
                raise HTTPException(409, "this routine was stopped")
        return dates.edited(old, body.title, body.rhythm, body.last_done, body.day)

    await store.change(routine_id, to)
    return await _listed(body.day)


@router.post("/{routine_id}/later", response_model=Routines)
async def put_off(routine_id: uuid.UUID, body: Later) -> Routines:
    def act(routine: Routine) -> Routine:
        if not isinstance(routine.rhythm, Counted):
            raise HTTPException(422, "a routine on a fixed day is skipped, not put off")
        return dates.later(routine, body.on)

    return await _tap(routine_id, body, act)


@router.post("/{routine_id}/undo", response_model=Routines)
async def undo(routine_id: uuid.UUID, body: Undo) -> Routines:
    def to(old: Routine | None) -> Routine:
        old = _shown(old, body.rev)
        if old.prev is None and not old.stopped:
            raise HTTPException(409, "there is nothing to undo")
        return dates.undo(old)

    await store.change(routine_id, to)
    return await _listed(body.day)


@router.post("/{routine_id}/{verb}", response_model=Routines)
async def tap(routine_id: uuid.UUID, verb: Literal["done", "skip", "stop"], body: Tap) -> Routines:
    acts: dict[str, Callable[[Routine], Routine]] = {
        "done": lambda r: dates.done(r, body.day),
        "skip": lambda r: dates.skip(r, body.day),
        "stop": dates.stop,
    }
    return await _tap(routine_id, body, acts[verb])
