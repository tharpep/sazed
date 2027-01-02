"""How each tool's action is taken back: a recipe turns a call into its inverse."""

from collections.abc import Callable
from typing import Any

from app.agent.context import (
    FILING_TOOL,
    PUT_TOOL,
    START_TOOL,
    STOP_TOOL,
    TAKE_OFF_TOOL,
    UNDO_TOOL,
)

Inverse = dict[str, Any]
Recipe = Callable[[dict[str, Any], dict[str, Any]], Inverse | None]


def _unfile(args: dict[str, Any], result: dict[str, Any]) -> Inverse | None:
    path, version = result.get("path"), result.get("version")
    if not isinstance(path, str) or not isinstance(version, str):
        return None
    return {"tool": UNDO_TOOL, "args": {"path": path, "version": version}}


def _take_off(args: dict[str, Any], result: dict[str, Any]) -> Inverse | None:
    list_id, item = result.get("list"), result.get("item")
    if not isinstance(list_id, str) or not isinstance(item, str):
        return None
    return {"tool": TAKE_OFF_TOOL, "args": {"list": list_id, "item": item}}


def _take_back(args: dict[str, Any], result: dict[str, Any]) -> Inverse | None:
    list_id = result.get("list")
    return {"tool": STOP_TOOL, "args": {"list": list_id}} if isinstance(list_id, str) else None


RECIPES: dict[str, Recipe] = {
    FILING_TOOL: _unfile,
    PUT_TOOL: _take_off,
    START_TOOL: _take_back,
}
