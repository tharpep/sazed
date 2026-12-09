"""Handlers for the `devices` and `send_to_device` tools (INTERNAL; defined in agent/tools.py)."""

import json
from typing import Any

from app import notices
from app.devices import service, store

DEVICE_TOOL_NAMES = frozenset({"devices", "send_to_device"})


async def handle(name: str, args: dict[str, Any]) -> str:
    if name == "devices":
        rows = await store.list_all()
        return json.dumps({"devices": [service.tool_view(r) for r in rows]})
    if name == "send_to_device":
        return await _send(args)
    return f"Error: unknown device tool {name}"


def _names(rows: list[dict[str, Any]]) -> str:
    return ", ".join(r["name"] for r in rows) or "none"


async def _send(args: dict[str, Any]) -> str:
    kind, url, text, title = args.get("kind"), args.get("url"), args.get("text"), args.get("title")
    if problem := service.send_problem(kind, url, text, title):
        return f"Error: {problem}"
    wanted = args.get("device")
    if wanted is not None and not isinstance(wanted, str):
        return "Error: device must be a string"
    rows = await store.list_all()
    approved = [r for r in rows if r["approved_at"] is not None]
    action = service.action_for(kind)
    if wanted:
        device = service.match_device(rows, wanted)
        if device is None:
            return f"Error: no device is called {wanted!r}; devices are: {_names(approved)}"
    else:
        device = service.current_device(rows, action)
    if device is None and kind == "notify":
        body = service.phone_body(text, url)
        pushed = await notices.notify_simple("routine", title, body, url=url)
        return json.dumps({"device": None, "delivered": "phone" if pushed else "none"})
    if device is None:
        able = [r for r in approved if action in r["actions"]]
        return f"Error: no device that takes {action} is online; devices are: {_names(able)}"
    try:
        out = await service.send(device["id"], kind, url, text, title, source="chat")
    except service.SendError as e:
        return f"Error: {e.detail}"
    return json.dumps({"device": device["name"]} | out)
