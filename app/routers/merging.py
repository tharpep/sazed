"""The console's merge view and presses. No agent tool and no MCP route reaches these."""

from collections.abc import Awaitable
from typing import Any, TypeVar

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.board import merging

router = APIRouter()
T = TypeVar("T")


class Press(BaseModel):
    head_sha: str = Field(..., min_length=1, max_length=64)


async def _answer(call: Awaitable[T]) -> T:
    try:
        return await call
    except merging.NotFound as e:
        raise HTTPException(404, str(e)) from e
    except merging.Refusal as e:
        raise HTTPException(e.status, e.detail) from e
    except merging.GatewayError as e:
        raise HTTPException(502, str(e)) from e


@router.get("/{card_id}/merge")
async def get_merge(card_id: str) -> dict[str, Any]:
    return await _answer(merging.view(card_id))


@router.get("/{card_id}/merge/live")
async def get_live(card_id: str) -> dict[str, Any]:
    return await _answer(merging.live_now(card_id))


@router.post("/{card_id}/merge")
async def press_merge(card_id: str, body: Press) -> dict[str, Any]:
    return await _answer(merging.merge(card_id, body.head_sha))


@router.post("/{card_id}/merge/undo")
async def press_undo(card_id: str) -> JSONResponse:
    made, found = await _answer(merging.undo(card_id))
    return JSONResponse(found, status_code=201 if made else 200)
