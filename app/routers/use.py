"""What gets used: the console counts a page open, and reads the week's counts back."""

from typing import Any, Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.use import service

router = APIRouter()


class OpenIn(BaseModel):
    page: str = Field(pattern=r"^[a-z][a-z-]{0,19}(:[a-z][a-z-]{0,29})?$")
    device: Literal["phone", "pc", "wall"]


@router.post("/opens", status_code=204)
async def count(body: OpenIn) -> None:
    await service.count(body.page, body.device)


@router.get("")
async def week() -> dict[str, Any]:
    return await service.week()
