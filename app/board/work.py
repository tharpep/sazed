"""One call to start a piece of board work and one to finish it."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from app.backlog import store as backlog
from app.board import autolink, comments, events, plans, projects, results
from app.board import service as board_service
from app.db import get_pool
from app.jobs import store as jobs
from app.sessions import service as sessions
from app.sessions import store as sessions_store

LABEL_HOLDS = timedelta(minutes=30)
DEFAULT_SESSION = "Claude session"
LISTED = 5
NOTE_LIMIT = 4000
READY = "Ready to start"

_PROJECT_KEYS = (
    "slug",
    "title",
    "state",
    "tier",
    "summary",
    "repos",
    "lines",
    "latest_update",
    "latest_update_at",
)


class WorkError(ValueError):
    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


async def ids(short: str) -> list[dict[str, str]]:
    """Every item and job whose id starts with `short`."""
    items = await backlog.cards_by_id_prefix([short])
    found = [{"id": f"item:{r['id']}", "title": r["title"]} for r in items]
    return found + [
        {"id": f"job:{r['id']}", "title": r["title"]} for r in await jobs.by_id_prefix(short)
    ]


async def _item(item_id: uuid.UUID) -> dict[str, Any]:
    item = await backlog.get_item(item_id)
    if item is None:
        raise WorkError(f"no card item:{item_id}", 404)
    return item


async def _home(item: dict[str, Any] | None) -> str | None:
    """The slug of the project the card's step is in."""
    if not item or not item["workstream_id"]:
        return None
    found = (await sessions_store.projects_by_workstream()).get(str(item["workstream_id"]))
    return found["slug"] if found else None


async def _holding(repo: str) -> list[dict[str, Any]]:
    name = autolink.repo_name(repo)
    return [
        p
        for p in await projects.list_projects()
        if p["state"] == "active" and name in {autolink.repo_name(r) for r in p["repos"]}
    ]


def _find(cards: list[dict[str, Any]], card_id: str) -> dict[str, Any] | None:
    return next((c for c in cards if c["id"] == card_id), None)


def _refusal(item: dict[str, Any], card: dict[str, Any] | None, take: bool) -> str | None:
    if not take:
        return "take was false"
    if card is None:
        return f"the card is {item['status']}"
    if card["stage"] == "done":
        return "the card is done"
    if card["stage"] == "inbox":
        return "the card is still in the inbox; Pryce triages it first"
    return None


def _holder(
    item: dict[str, Any],
    reporting: dict[str, Any] | None,
    session: str | None,
    branch: str | None,
) -> dict[str, Any] | None:
    """The other session on the card: one reporting and live, or one that labelled it lately."""
    now = datetime.now(UTC)
    status = sessions.status(reporting, now) if reporting else None
    live = status == "running" or (
        status == "idle" and sessions.open_question(reporting) is not None
    )
    if session:
        own_card = session == item["session_label"]
    else:
        own_card = bool(branch) and branch == item["session_branch"]
    own_report = own_card or bool(
        reporting
        and (
            session in (reporting["session_id"], sessions.short_id(reporting["session_id"]))
            or (
                branch and branch == reporting["branch"] and not (session and item["session_label"])
            )
        )
    )
    labelled = bool(item["session_label"]) and now - item["updated_at"] < LABEL_HOLDS
    if not ((live and not own_report) or (labelled and not own_card)):
        return None
    return {
        "session": item["session_label"] or sessions.short_id(reporting["session_id"]),
        "status": status,
        "last_heard_at": reporting["last_heard_at"] if reporting else None,
        "branch": item["session_branch"] or (reporting["branch"] if reporting else None),
    }


async def _take(
    item: dict[str, Any],
    read: sessions.BoardRead,
    *,
    session: str | None,
    branch: str | None,
    take: bool,
    take_over: bool,
) -> dict[str, Any]:
    card_id = f"item:{item['id']}"
    reporting = sessions.sessions_by_card(read.sessions, read.links).get(card_id)
    holder = _holder(item, reporting, session, branch)
    reason = _refusal(item, _find(read.cards, card_id), take)
    if reason is None and holder and not take_over:
        reason = f"another session is on it: {holder['session']}"
    if reason is None:
        taken = await backlog.take_item(
            item["id"],
            label=session or DEFAULT_SESSION,
            branch=branch,
            suggested=autolink.suggested_branch(item["id"], item["title"]),
            own_label=session,
            take_over=take_over,
            holds=LABEL_HOLDS,
        )
        if taken:
            return {"taken": True, "not_taken": None, "held_by": holder}
        now_held = await _item(item["id"])
        reason = "the card changed while you were taking it; another session has it or it closed"
        holder = _holder(now_held, None, session, branch)
    return {"taken": False, "not_taken": reason, "held_by": holder}


def _card(item: dict[str, Any], card: dict[str, Any] | None) -> dict[str, Any]:
    """Stage and next are from before the take; off the board, the status stands in for them."""
    board = card or {"stage": item["status"], "next": "", "pr": None, "plan_approval": None}
    return {
        "id": f"item:{item['id']}",
        "title": item["title"],
        "summary": item["summary"],
        "why": item["why"],
        "note": item["note"],
        "stage": board["stage"],
        "next": board["next"],
        "branch": item["session_branch"],
        "pr": board["pr"],
        "part": item["part"],
        "suggested_branch": autolink.suggested_branch(item["id"], item["title"]),
        "plan_approval": board["plan_approval"],
    }


def _step(project: dict[str, Any], item: dict[str, Any] | None) -> dict[str, Any] | None:
    if item and item["workstream_id"]:
        wanted = str(item["workstream_id"])
    else:
        wanted = (project["current"] or {}).get("id")
    step = next((w for w in project["workstreams"] if w["id"] == wanted), None)
    if step is None:
        return None
    return {
        "id": step["id"],
        "title": step["title"],
        "summary": step["summary"],
        "done": step["progress"]["done"],
        "total": step["progress"]["total"],
    }


async def _plan(project: dict[str, Any], item: dict[str, Any] | None) -> dict[str, Any] | None:
    slug, section = project["plan"], None
    if item and item["plan_id"]:
        slug = (await events.state(item["id"]))["plan_slug"]
        section = item["plan_section"]
    if not slug:
        return None
    try:
        plan = await plans.get_plan(slug)
    except plans.PlanError:
        return None
    found = next((s for s in plan["sections"] if s["id"] == section), None)
    return {
        "slug": plan["slug"],
        "title": plan["title"],
        "state": plan["state"],
        "version": plan["version"],
        "section": {k: found[k] for k in ("id", "title", "text")} if found else None,
        "sections": [{"id": s["id"], "title": s["title"]} for s in plan["sections"]],
    }


def _next_cards(project: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The first cards ready to start, and the first in Next that need a yes."""
    ready: list[dict[str, Any]] = []
    needs_yes: list[dict[str, Any]] = []
    for step in project["workstreams"]:
        for card in step["cards"]:
            if card["stage"] != "next":
                continue
            row = {
                "id": card["id"],
                "title": card["title"],
                "short": card.get("short"),
                "step": step["title"],
            }
            (ready if card["next"] == READY else needs_yes).append(row)
    return ready[:LISTED], needs_yes[:LISTED]


async def _project(slug: str) -> dict[str, Any]:
    found = await projects.get_project(slug)
    if found is None:
        raise WorkError(f"no project {slug!r}", 404)
    return found


async def start(
    *,
    project: str | None,
    repo: str | None,
    card: uuid.UUID | None,
    session: str | None,
    branch: str | None,
    take: bool,
    take_over: bool,
) -> dict[str, Any]:
    branch = autolink.matchable_branch(branch)
    item = await _item(card) if card else None
    slug = await _home(item) or project
    if slug is None:
        matches = await _holding(repo) if repo else []
        if len(matches) > 1:
            listed = {"projects": [{k: p[k] for k in ("slug", "title", "lines")} for p in matches]}
            if item:
                why = "several projects hold this repo; call again naming the project"
                listed |= {"taken": False, "not_taken": why}
            return listed
        if not matches:
            what = f"holds the repo {repo!r}" if repo else "has this card on a step"
            raise WorkError(f"no active project {what}; name one with project", 404)
        slug = matches[0]["slug"]
    found = await _project(slug)
    taking: dict[str, Any] = {"taken": False, "not_taken": None, "held_by": None}
    shown = None
    if item:
        card_id = f"item:{item['id']}"
        read = await board_service.read(all_done=True)
        taking = await _take(
            item, read, session=session, branch=branch, take=take, take_over=take_over
        )
        item = await _item(item["id"])
        if taking["taken"]:
            found = await _project(slug)
        shown = _card(item, _find(read.cards, card_id))
    ready, needs_yes = _next_cards(found)
    reads = take and (item is None or taking["taken"])
    return {
        "project": {k: found[k] for k in _PROJECT_KEYS},
        "waits": found.get("waits", []),
        "step": _step(found, item),
        "plan": await _plan(found, item),
        "card": shown,
        **taking,
        "ready": ready,
        "needs_yes": needs_yes,
        "comments": await comments.open_for_claude(
            uuid.UUID(found["id"]), (session or DEFAULT_SESSION) if reads else None
        ),
    }


def _refuse_finish(row: dict[str, Any], outcome: str, session: str | None) -> None:
    holder = row["session_label"]
    if outcome in ("paused", "in_review") and session and holder and holder != session:
        raise WorkError(f"the card is now another session's: {holder}", 409)
    if outcome in ("paused", "in_review", "dropped") and row["status"] == "done":
        raise WorkError(f"the card is already done, so it can't be finished as {outcome}", 409)


def _changes(
    row: dict[str, Any], outcome: str, link: dict[str, Any], note: str | None
) -> dict[str, Any]:
    """The card's writes; none for a card that is already done."""
    if row["status"] == "done":
        return {}
    fields = dict(link)
    if note and note.strip():
        added = f"{row['note']}\n{note.strip()}" if row["note"] else note.strip()
        fields["note"] = added[-NOTE_LIMIT:]
    if outcome == "shipped":
        fields["status"] = "done"
    elif outcome == "dropped":
        fields["status"] = "dismissed"
    elif outcome == "paused":
        fields |= {"session_label": None, "session_branch": None}
    return fields


async def finish(
    card: uuid.UUID,
    *,
    outcome: str,
    link: dict[str, Any],
    note: str | None,
    project_note: str | None,
    note_seen: datetime | None,
    session: str | None,
    changed: str | None = None,
    checks: list[str] | None = None,
) -> dict[str, Any]:
    """The card, its result and the project's note change in one transaction, or none does."""
    item = await _item(card)
    slug = await _home(item)
    if slug is None and project_note is not None:
        raise WorkError("the card is under no project, so project_note has nowhere to go")
    project = replaced = None
    async with get_pool().acquire() as conn, conn.transaction():
        if slug:
            old = await projects.lock_note(conn, slug, note_seen)
            project = {"slug": slug, "latest_update": old["text"], "latest_update_at": old["at"]}
        row = await backlog.lock_item(conn, card)
        _refuse_finish(row, outcome, session)
        fields = _changes(row, outcome, link, note)
        if fields:
            await backlog.write_item(conn, card, **fields)
        if changed:
            await results.write(conn, card, changed, checks or [])
        if project_note is not None:
            at = await projects.write_note(conn, slug, project_note)
            project |= {"latest_update": project_note, "latest_update_at": at}
            replaced = old if old["text"] else None
    if "status" in fields:
        await backlog.normalize_ranks()
    card_id = f"item:{card}"
    shown = _find(await board_service.cards(all_done=True), card_id)
    if shown is None:
        shown = {"title": item["title"], "stage": fields.get("status", item["status"]), "next": ""}
    return {
        "card": {"id": card_id} | {k: shown[k] for k in ("title", "stage", "next")},
        "project": project,
        "replaced": replaced,
        "result": await results.get(card),
    }
