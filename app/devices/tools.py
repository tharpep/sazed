"""Handler for the read-only `devices` tool (INTERNAL; its definition lives in agent/tools.py)."""

import json
from typing import Any

from app.devices import service, store

DEVICE_TOOL_NAMES = frozenset({"devices"})


async def handle(name: str, args: dict[str, Any]) -> str:
    if name != "devices":
        return f"Error: unknown device tool {name}"
    rows = await store.list_all()
    return json.dumps({"devices": [service.tool_view(r) for r in rows]})
