"""Home's swapped priorities, kept so every device shows the same three."""

import uuid
from datetime import date, datetime
from typing import Annotated, Self

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, model_validator

from app.home import store

router = APIRouter()

KEY_MAX = 200

Key = Annotated[str, Field(min_length=1, max_length=KEY_MAX, pattern=r"^[^\x00]*$")]


class SwapIn(BaseModel):
    day: date
    out_key: Key
    in_key: Key

    @model_validator(mode="after")
    def _differ(self) -> Self:
        if self.out_key == self.in_key:
            raise ValueError("out_key and in_key must differ")
        return self


class Swap(BaseModel):
    id: uuid.UUID
    out_key: str
    in_key: str
    at: datetime


class DaySwaps(BaseModel):
    day: date
    swaps: list[Swap]


@router.get("/swaps", response_model=DaySwaps)
async def get_swaps(day: date) -> DaySwaps:
    rows = await store.day_swaps(day)
    return DaySwaps(day=day, swaps=[Swap(**dict(r)) for r in rows])


@router.post("/swaps", response_model=Swap)
async def add_swap(body: SwapIn) -> Swap:
    row = await store.add(body.day, body.out_key, body.in_key)
    if row is None:
        raise HTTPException(409, "one of the keys is already swapped for that day")
    return Swap(**dict(row))


@router.delete("/swaps/{swap_id}", status_code=204)
async def undo_swap(swap_id: uuid.UUID) -> None:
    state = await store.undo(swap_id)
    if state == "missing":
        raise HTTPException(404, "no such swap")
    if state == "older":
        raise HTTPException(409, "only the day's newest swap can be undone")
