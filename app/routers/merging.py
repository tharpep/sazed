"""The console's merge view and presses. No agent tool and no MCP route reaches these."""

from collections.abc import Awaitable
from typing import Any, TypeVar

from fastapi import APIRouter, HTTPException

from app.board import merging

router = APIRouter()
T = TypeVar("T")


async def _answer(call: Awaitable[T]) -> T:
    try:
        return await call
    except merging.NotFound as e:
        raise HTTPException(404, str(e)) from e
    except merging.GatewayError as e:
        raise HTTPException(502, str(e)) from e


@router.get("/{card_id}/merge")
async def get_merge(card_id: str) -> dict[str, Any]:
    return await _answer(merging.view(card_id))
