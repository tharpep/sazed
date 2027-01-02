"""The Home page's summary: what needs Pryce, which agents are working, and what finished."""

import uuid
from datetime import UTC, datetime
from typing import Any

from app.board import actions, dispatch, service, store, waits
from app.jobs import service as jobs_service
from app.jobs import store as jobs
from app.sessions import service as sessions

DONE_WINDOW_HOURS = 24
DONE_SHOWN = 5


def working_view(job: dict[str, Any], steps: list[str], now: datetime) -> dict[str, Any]:
    started = job.get("started_at")
    params = job.get("params") or {}
    return {
        "kind": "job",
        "job_id": str(job["id"]),
        "title": job["title"],
        "status": job["status"],
        "agent": job["agent"],
        "model": job["model"],
        "profile": job["profile"],
        "repo": service._short_repo(params.get("repo")),
        "steps": steps[-2:][::-1],
        "tools": len(steps),
        "elapsed_s": int((now - started).total_seconds()) if started else 0,
        "timeout_s": params.get("timeout_s"),
        "actions": actions.describe(job),
    }


def done_view(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "succeeded": sum(r["status"] == "succeeded" for r in rows),
        "failed": sum(r["status"] != "succeeded" for r in rows),
        "latest": [
            {
                "job_id": str(r["id"]),
                "title": r["title"],
                "status": r["status"],
                "repo": service._short_repo(r["repo"]),
                "finished_at": r["finished_at"],
            }
            for r in rows[:DONE_SHOWN]
        ],
        "window_hours": DONE_WINDOW_HOURS,
    }


def plan_parts(board: sessions.BoardRead) -> dict[str, Any]:
    """Cards on an active plan whose plan waits for approval, in board order (ranked first), and
    how many cards are approved and ready to start. A plan-less card still reads "Plan to approve"
    on the board but is left out here, so the many cards with no plan cannot bury every other
    need."""
    return {
        "plans_to_approve": [
            c
            for c in board.cards
            if c["kind"] == "item"
            and c["next"] == "Plan to approve"
            and c["plan_id"] in board.active_plans
        ],
        "ready_to_start": sum(c["next"] == "Ready to start" for c in board.cards),
    }


class Summary(dict):
    """The Home summary, with what the live feed reads from it and Home does not."""

    by_hand: list[dict[str, Any]]
    session_plans: dict[str, Any]
    job_trails: dict[str, list[list[Any]]]


async def summary() -> Summary:
    board = await service.read()
    needs = [c for c in board.cards if c["stage"] == "needs_me"]
    asking = [uuid.UUID(c["job_id"]) for c in needs if c["job_status"] == "needs_input"]
    asked = await store.questions(asking) if asking else {}
    for c in needs:
        c |= asked.get(c["job_id"]) or {"question": None, "choices": []}
    now = datetime.now(UTC)
    working = []
    job_trails = {}
    for job in await store.working_jobs():
        events = await jobs.get_recent_events(job["id"], 500)
        job_trails[str(job["id"])] = jobs_service.step_trail(events)
        working.append(working_view(job, jobs_service.recent_steps(events, limit=10_000), now))
    dispatch_working, dispatch_needs = await dispatch.command_parts(now)
    working += dispatch_working
    needs += dispatch_needs
    found = Summary(
        needs=needs,
        working=working,
        done=done_view(await store.finished_since(DONE_WINDOW_HOURS)),
        **await sessions.command_part(board, now),
        **plan_parts(board),
    )
    found.by_hand = [c for c in board.cards if waits.kind(c) == "hand"]
    found.session_plans = {s["session_id"]: s.get("plan") for s in board.sessions}
    found.job_trails = job_trails
    return found
