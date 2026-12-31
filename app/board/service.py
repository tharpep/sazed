"""The board (plans/13): one flat card shape from every source, read by the console and the MCP.

A new kind of work is one more source here. Stages come from `stages`, never from the clients.
Cards carry `actions` as data, from `actions.offered`.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from app.backlog import store as backlog
from app.board import actions, events, names, prs, stages, store, waits
from app.board.about import about
from app.config import settings
from app.jobs import store as jobs
from app.sessions import service as sessions
from app.sessions import store as sessions_store

DONE_WINDOW = timedelta(days=14)
MERGED_WINDOW = timedelta(days=7)

_NEEDS_ME_FIRST = {"needs_input": 0, "needs_approval": 1}


def _short_repo(repo: str | None) -> str | None:
    return repo.split("/")[-1] if repo else None


def _pr_fields(chain: list[dict[str, Any]]) -> dict[str, Any]:
    """The newest PR details in the chain; a follow-up doesn't always repeat them."""
    for job in reversed(chain):
        meta = job.get("meta") or {}
        if meta.get("pr_number"):
            return {
                "pr_number": meta["pr_number"],
                "pr_url": meta.get("pr_url"),
                "pr_draft": bool(meta.get("pr_draft")),
            }
    return {"pr_number": None, "pr_url": None, "pr_draft": False}


def _job_fields(chain: list[dict[str, Any]]) -> dict[str, Any]:
    if not chain:
        return {
            "job_id": None,
            "job_status": None,
            "ci_state": None,
            "fix_count": 0,
            **_pr_fields([]),
        }
    tail = chain[-1]
    return {
        "job_id": str(tail["id"]),
        "job_status": tail["status"],
        "ci_state": (tail.get("meta") or {}).get("ci_state"),
        "fix_count": sum(j["requested_by"].startswith("ci-fix:") for j in chain),
        **_pr_fields(chain),
    }


def _session_name(item: dict[str, Any], session: dict[str, Any] | None) -> str:
    """Never null: the console's card schema requires a string (pinned by
    test_session_link_always_names_its_session)."""
    if item["session_label"]:
        return item["session_label"]
    if session:
        return sessions.short_id(session["session_id"])
    if item["session_branch"]:
        return item["session_branch"]
    if item["pr_number"]:
        return f"{item['pr_repo'] or ''}#{item['pr_number']}"
    return "terminal session"


def _session_link(item: dict[str, Any], session: dict[str, Any] | None = None) -> dict | None:
    """The link a session set by hand (migration 033), plus the reporting session linked to the
    card, if any (migration 039)."""
    if not (item["session_label"] or item["session_branch"] or item["pr_number"] or session):
        return None
    return {
        "session": _session_name(item, session),
        "branch": item["session_branch"],
        "pr_repo": item["pr_repo"],
        "pr_number": item["pr_number"],
        **sessions.card_fields(session, datetime.now(UTC)),
    }


def _pr(ref: dict[str, Any] | None, snaps: dict[prs.Key, dict[str, Any]]) -> dict[str, Any] | None:
    return prs.block(ref, snaps.get(prs.key(ref["repo"], ref["number"])) if ref else None)


def _item_card(
    item: dict[str, Any],
    chain: list[dict[str, Any]],
    snaps: dict[prs.Key, dict[str, Any]],
    session: dict[str, Any] | None = None,
) -> dict[str, Any]:
    live = chain if item["status"] == "approved" else []
    tail = live[-1] if live else None
    pr = _pr(prs.item_ref(item, chain), snaps)
    stage, next_step = stages.item_stage(item, tail, pr=pr, reporting=session is not None)
    times = [item["updated_at"]]
    times += [t for job in live for t in (job["created_at"], job["finished_at"]) if t]
    updated = max(times)
    # decided_at is stamped when an item turns done, and later edits leave it alone. An approved
    # item whose PR merged is done until sync_pr_states marks it so, minutes later.
    finished = (item["decided_at"] if item["status"] == "done" else None) or updated
    repo = (tail.get("params") or {}).get("repo") if tail else None
    return {
        "id": f"item:{item['id']}",
        "kind": "item",
        "source": "backlog",
        "title": item["title"],
        "short": names.shown(item),
        "stage": stage,
        "next": next_step,
        "updated_at": updated,
        "done_at": finished if stage == "done" else None,
        "repo": _short_repo(repo or (item["repos"][0] if item["repos"] else None)),
        "item_type": item["type"],
        "effort": item["effort"],
        "impact": item["impact"],
        "rank": item["rank"],
        "about": about(item["opening"]) if item["rank"] is not None else None,
        "workstream_id": str(item["workstream_id"]) if item["workstream_id"] else None,
        "plan_id": str(item["plan_id"]) if item["plan_id"] else None,
        "plan_section": item["plan_section"],
        "plan_version": item["plan_version"],
        "part": item["part"],
        "session_link": _session_link(item, session),
        "plan_approval": events.approval_block(item),
        "started": events.started_block(item),
        "actions": actions.describe(tail),
        **_job_fields(live),
        "pr": pr,
        "merges": False,
        "not_live": False,
    }


def _job_card(job: dict[str, Any], snaps: dict[prs.Key, dict[str, Any]]) -> dict[str, Any]:
    stage, next_step = stages.job_stage(job)
    updated = job["finished_at"] or job["started_at"] or job["created_at"]
    return {
        "id": f"job:{job['id']}",
        "kind": "job",
        "source": "jobs",
        "title": job["title"],
        "short": None,
        "stage": stage,
        "next": next_step,
        "updated_at": updated,
        "done_at": updated if stage == "done" else None,
        "repo": _short_repo((job.get("params") or {}).get("repo")),
        "item_type": None,
        "effort": None,
        "impact": None,
        "rank": None,
        "about": None,
        "workstream_id": None,
        "plan_id": None,
        "plan_section": None,
        "plan_version": None,
        "part": None,
        "session_link": None,
        "plan_approval": None,
        "started": None,
        "actions": actions.describe(job),
        **_job_fields([job]),
        "pr": _pr(prs.job_ref(job), snaps),
        "merges": False,
        "not_live": False,
    }


def _shows_alone(job: dict[str, Any], linked: set[Any]) -> bool:
    """Automations run all day, so their jobs only show when they're waiting on Pryce."""
    if job["id"] in linked:
        return False
    if job["requested_by"].startswith("automation"):
        return stages.job_stage(job)[0] == "needs_me"
    return True


def _order(card: dict[str, Any]) -> tuple:
    return (
        card["rank"] is None,
        card["rank"] or 0,
        _NEEDS_ME_FIRST.get(card["job_status"], 2),
        -card["updated_at"].timestamp(),
    )


def within_done_window(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cutoff = datetime.now(UTC) - DONE_WINDOW
    return [c for c in cards if c["stage"] != "done" or c["done_at"] >= cutoff]


def merged_pr(card: dict[str, Any] | None) -> bool:
    return ((card or {}).get("pr") or {}).get("state") == "merged"


async def _mark_merges(item_cards: list[dict[str, Any]]) -> None:
    """Set each card's `not_live` and `merges` from its merge events."""
    with_pr = {uuid.UUID(c["id"].removeprefix("item:")): c for c in item_cards if c["pr"]}
    if not with_pr:
        return
    rows: dict[uuid.UUID, list[dict[str, Any]]] = {}
    for row in await events.merge_rows(item_ids=list(with_pr)):
        rows.setdefault(row["item_id"], []).append(row)
    by_id = {c["id"]: c for c in item_cards}
    recent = datetime.now(UTC) - MERGED_WINDOW
    for item_id, card in with_pr.items():
        pr = card["pr"]
        found = events.latest_of(rows.get(item_id, []), pr["repo"], pr["number"])
        word = events.newest_word(found)
        undo = (found.get("undo_opened") or {}).get("detail", {}).get("undo_card")
        card["not_live"] = bool(
            word
            and word["kind"] == "not_live"
            and word["at"] > recent
            and card["stage"] == "done"
            and not merged_pr(by_id.get(undo))
        )
        here = found.get("merged_here")
        card["merges"] = waits.kind(card) == "merge" or bool(here and here["at"] > recent)


async def read(
    *, all_done: bool = False, made: dict[str, datetime] | None = None
) -> sessions.BoardRead:
    """The cards with their reporting sessions. Links are worked out against every item card's
    stage, so the card side and the session side agree on which cards are open."""
    plan_states = await events.states()
    items = [item | plan_states.get(item["id"], {}) for item in await store.items()]
    if made is not None:
        made.update({f"item:{item['id']}": item["created_at"] for item in items})
    chains = await store.chains()
    active = await store.active_jobs()
    snaps = await store.pr_snapshots()
    reporting_sessions = await sessions_store.recent(settings.session_live_hours)
    linked = {job["id"] for chain in chains.values() for job in chain}
    item_cards = [_item_card(item, chains.get(item["id"], []), snaps) for item in items]
    candidates = sessions.candidates_from_cards(item_cards)
    links = {s["session_id"]: sessions.link(s, candidates) for s in reporting_sessions}
    reporting = sessions.sessions_by_card(reporting_sessions, links)
    for item, item_card in zip(items, item_cards, strict=True):
        if session := reporting.get(item_card["id"]):
            item_card["session_link"] = _session_link(item, session)
            if item.get("started_at"):
                item_card.update(_item_card(item, chains.get(item["id"], []), snaps, session))
    await _mark_merges(item_cards)
    result = item_cards + [_job_card(job, snaps) for job in active if _shows_alone(job, linked)]
    if not all_done:
        result = within_done_window(result)
    active_plans = {str(i["plan_id"]) for i in items if i.get("plan_active")}
    return sessions.BoardRead(sorted(result, key=_order), reporting_sessions, links, active_plans)


async def cards(
    *,
    all_done: bool = False,
    made: dict[str, datetime] | None = None,
    active_plans: set[str] | None = None,
) -> list[dict[str, Any]]:
    """The board's cards; `made` (when each was filed) and `active_plans` are filled if given."""
    found = await read(all_done=all_done, made=made)
    if active_plans is not None:
        active_plans.update(found.active_plans)
    return found.cards


async def card(card_id: str) -> dict[str, Any] | None:
    """One card with the detail a reader needs: the item's text, or the job's question."""
    found = next((c for c in await cards(all_done=True) if c["id"] == card_id), None)
    if found is None:
        return None
    kind, _, raw_id = card_id.partition(":")
    if kind == "item":
        item = await backlog.get_item(uuid.UUID(raw_id))
        found |= {"summary": item["summary"], "why": item["why"], "note": item["note"]}
    found["history"] = await events.history(uuid.UUID(raw_id)) if kind == "item" else []
    if found["job_id"]:
        job = await jobs.get_job(uuid.UUID(found["job_id"]))
        meta = job.get("meta") or {}
        found |= {
            "question": meta.get("question") if job["status"] == "needs_input" else None,
            "tests": meta.get("tests"),
            "checks": meta.get("checks"),
        }
    return found


def board(all_cards: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "stages": list(stages.STAGES),
        "counts": {s: sum(c["stage"] == s for c in all_cards) for s in stages.STAGES},
        "cards": all_cards,
    }
