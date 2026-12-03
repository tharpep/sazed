"""Handlers for Sazed's board and plan read tools (INTERNAL; definitions live in agent/tools.py).

They read the board in-process and shape it with `views`, so chat gets the gateway MCP tools'
shapes without a round trip through the gateway. Read-only: approving, starting and moving cards
stay with Pryce and the console.
"""

import re
import uuid
from typing import Any

from app.backlog import store as backlog
from app.board import command, plans, projects, service, stages, views

BOARD_TOOL_NAMES = frozenset(
    {"board_command", "board_projects", "board_list", "board_card", "plan_list", "plan_read"}
)

_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,80}")
_CLOSED_VIEWS = ("done", "dismissed", "parked")
_PLAN_STATES = ("draft", "active", "done", "superseded")


def _card_id(value: Any) -> str:
    kind, _, raw = str(value).partition(":")
    if kind not in ("item", "job"):
        raise ValueError("card_id must be item:<uuid> or job:<uuid>, as board_list gives it")
    return f"{kind}:{uuid.UUID(raw)}"


def _slug(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _SLUG.fullmatch(value):
        raise ValueError(f"{what} must be a slug (a-z 0-9 -), as board_projects or plan_list give")
    return value


async def _run(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "board_command":
        return views.command_view(views.jsonable(await command.summary()))

    if name == "board_projects":
        detail = args.get("detail") or "summary"
        if detail not in ("summary", "full"):
            raise ValueError("detail must be summary or full")
        found = await projects.list_projects(include_closed=bool(args.get("include_closed")))
        return views.projects_view(views.jsonable(found), detail)

    if name == "board_list":
        view = args.get("view") or "board"
        if view in _CLOSED_VIEWS:
            items = await backlog.list_items(None, view, 500)
            return views.backlog_list_view(views.jsonable(items))
        if view != "board":
            raise ValueError("view must be board, done, dismissed or parked")
        stage = args.get("stage")
        if stage is not None and stage not in stages.STAGES:
            raise ValueError(f"stage must be one of {', '.join(stages.STAGES)}")
        board = service.board(await service.cards())
        return views.list_view(views.jsonable(board), stage)

    if name == "board_card":
        found = await service.card(_card_id(args.get("card_id")))
        if found is None:
            raise ValueError("no such card; list them with board_list")
        return views.card_view(views.jsonable(found))

    if name == "plan_list":
        project = args.get("project")
        state = args.get("state")
        if project is not None:
            project = _slug(project, "project")
        if state is not None and state not in _PLAN_STATES:
            raise ValueError(f"state must be one of {', '.join(_PLAN_STATES)}")
        return views.plan_list_view(views.jsonable(await plans.list_plans(project, state)))

    if name == "plan_read":
        version = args.get("version")
        if version is not None and (not isinstance(version, int) or version < 1):
            raise ValueError("version must be a whole number from 1")
        found = await plans.get_plan(_slug(args.get("slug"), "slug"), version)
        return views.plan_view(views.jsonable(found))

    raise ValueError(f"unknown board tool {name}")


async def handle(name: str, args: dict[str, Any]) -> str:
    try:
        return views.dumps(await _run(name, args))
    except ValueError as e:
        return f"Error: {e}"
