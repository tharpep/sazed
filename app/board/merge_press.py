"""The console's presses: merging what was shown, and taking a merge back."""

import asyncio
import logging
import uuid
import weakref
from datetime import UTC, datetime
from typing import Any

import httpx

from app.backlog import store as backlog
from app.board import events, merge_view, merging, prs, store
from app.db import get_pool

logger = logging.getLogger(__name__)

TAKE_BACK = ("Only this change is removed.", "Anything merged since stays.")
_TITLE_MAX = 72
_NEVER_REACHED = (httpx.ConnectError, httpx.ConnectTimeout)
_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()


def _lock(repo: str, number: int) -> asyncio.Lock:
    """The process's one lock for this pull request, dropped once nobody holds it."""
    key = f"{repo.lower()}#{number}"
    lock = _locks.get(key)
    if lock is None:
        lock = _locks[key] = asyncio.Lock()
    return lock


async def _look(repo: str, number: int) -> dict[str, Any] | None:
    try:
        async with asyncio.timeout(merging.PRESS_LOOK_S):
            return await merging.pull(repo, number)
    except Exception:
        logger.warning("%s#%s could not be looked at", repo, number, exc_info=True)
        return None


async def _send(repo: str, number: int, head_sha: str) -> tuple[str, str | None]:
    """Merge that commit: ("merged", its sha), ("refused", reason) or ("unsent", None)."""
    try:
        async with asyncio.timeout(merging.PRESS_MERGE_S):
            reply = await merging.ask(
                "put",
                f"{repo}/pulls/{number}/merge",
                json={"sha": head_sha},
                timeout=merging.PRESS_MERGE_S,
            )
        if isinstance(reply, dict) and reply.get("merged"):
            return "merged", reply.get("sha")
        raise merging.GatewayError("the gateway's answer names no merge")
    except Exception as e:
        logger.warning("Merge of %s#%s gave no success", repo, number, exc_info=True)
        status = e.status if isinstance(e, merging.GatewayError) else None
        turned_down = status is not None and 400 <= status < 500 and status != 409
        if turned_down or isinstance(e.__cause__, _NEVER_REACHED):
            return "unsent", None
        pr = await _look(repo, number)
        if pr and prs.state(pr) == "merged" and prs.head_sha(pr) == head_sha:
            return "merged", pr.get("merge_commit_sha")
        if status == 409 and pr and prs.state(pr) != "merged":
            return "refused", str(e)
        raise merging.Refusal(502, "unknown") from e


def _check(facts: dict[str, Any], head_sha: str) -> None:
    if facts["head_sha"] != head_sha:
        reason = "the pull request has another commit now"
        raise merging.Refusal(409, "changed", reason, merging.shape(facts))
    if why := merge_view.blocked(facts):
        raise merging.Refusal(409, "blocked", why, merging.shape(facts))


async def _merge_now(card: dict[str, Any], facts: dict[str, Any]) -> None:
    """Send the merge, marked before it leaves; return only once it is known merged."""
    repo, number = facts["repo"], facts["number"]
    item_id = merging.uuid_of(card["id"])
    about = {"repo": repo, "number": number, "head_sha": facts["head_sha"]}
    mark = about | {"base": facts["base"]}
    await events.record(get_pool(), item_id, "merge_sent", events.OWNER, mark)
    outcome, extra = await _send(repo, number, facts["head_sha"])
    if outcome == "unsent":
        await events.record(get_pool(), item_id, "merge_unsent", events.OWNER, about)
        raise merging.Refusal(502, "not_merged")
    if outcome == "refused":
        detail = about | {"reason": extra}
        await events.record(get_pool(), item_id, "merge_refused", events.OWNER, detail)
        view = merging.shape(facts | {"refused": extra})
        raise merging.Refusal(409, "refused", extra, view)
    try:
        await events.record_once(item_id, "merged_here", events.OWNER, mark | {"sha": extra})
    except Exception:
        logger.exception("%s#%s merged, and recording it failed", repo, number)
    await merging.close_card(repo, number, card["job_id"])


async def _store_snapshot(facts: dict[str, Any]) -> None:
    """The board's row for a pull request just merged, ahead of the CI watcher."""
    repo, number = facts["repo"], facts["number"]
    now = datetime.now(UTC).isoformat()
    pr = facts["_pull"] | {"state": "closed", "merged": True, "merged_at": now}
    checks = facts["_checks"] | {"flags": await merging.snapshot_flags(repo, number, pr)}
    found = prs.snapshot(pr, checks, facts["_review"])
    await store.save_pr_snapshot(prs.key(repo, number), found)


async def _merged_view(card_id: str, facts: dict[str, Any], *, sent: bool) -> dict[str, Any]:
    """The view after a merge, made from the last read when a fresh one does not come in time."""
    try:
        async with asyncio.timeout(merging.PRESS_VIEW_S):
            if sent:
                try:
                    await _store_snapshot(facts)
                except Exception:
                    logger.exception("The snapshot of %s's merge was not stored", card_id)
            found = await merging.view(card_id)
        if found["state"] == "merged":
            return found
    except Exception:
        logger.warning("The view of %s after its merge failed", card_id, exc_info=True)
    return merging.shape(
        facts
        | {
            "state": "merged",
            "merged_at": facts["merged_at"] or datetime.now(UTC).isoformat(),
            "live": facts["live"] or {"state": "waiting", "at": None, "url": None},
            "refused": None,
            "waiting_since": None,
        }
    )


async def merge(card_id: str, head_sha: str) -> dict[str, Any]:
    """Merge the commit that was shown, or raise a Refusal saying what is known."""
    card, cards = await merging.read_card(card_id)
    async with _lock(card["pr"]["repo"], int(card["pr"]["number"])):
        try:
            async with asyncio.timeout(merging.PRESS_READS_S):
                facts = await merging.read_facts(card, cards)
        except (merging.GatewayError, TimeoutError) as e:
            lost = await merging.is_sending(card)
            raise merging.Refusal(502, "unknown" if lost else "not_merged") from e
        sent = facts["state"] != "merged"
        if sent:
            _check(facts, head_sha)
            await _merge_now(card, facts)
    return await _merged_view(card_id, facts, sent=sent)


async def _take_back(
    card: dict[str, Any], cards: list[dict[str, Any]]
) -> tuple[str, dict[str, Any]]:
    """Open the revert, then file its card; the card's id and a view made from what is known."""
    try:
        async with asyncio.timeout(merging.PRESS_READS_S):
            facts = await merging.read_facts(card, cards)
    except TimeoutError as e:
        raise merging.GatewayError("the gateway did not answer in time") from e
    if facts["state"] != "merged":
        raise merging.Refusal(409, "not_merged", "the pull request is not merged")
    repo, number, title = facts["repo"], facts["number"], facts["title"]
    item_id = merging.uuid_of(card["id"])
    item = await backlog.get_item(item_id)
    new_id = uuid.uuid4()
    made = f"item:{new_id}"
    body = "\n".join(
        [
            "## Summary",
            *(f"- {line}" for line in TAKE_BACK),
            "",
            f"Reverts #{number}",
            "",
            "Kind: fix",
            f"Card: {str(new_id)[:8]}",
        ]
    )
    try:
        reply = await merging.ask(
            "post",
            f"{repo}/pulls/{number}/revert",
            json={"title": f"revert: {title}"[:_TITLE_MAX], "body": body},
            timeout=merging.PRESS_MERGE_S,
        )
    except merging.GatewayError as e:
        if e.status == 409:
            raise merging.Refusal(409, "refused", str(e)) from e
        raise
    opened = reply.get("number") if isinstance(reply, dict) else None
    if not isinstance(opened, int):
        raise merging.GatewayError("the gateway named no pull request")
    was_live = bool(facts["live"] and facts["live"]["state"] == "live")
    async with get_pool().acquire() as conn, conn.transaction():
        filed = await backlog.create_item(
            id=new_id,
            type_="planned",
            title=f"Take back: {title}",
            source="console",
            summary=" ".join(TAKE_BACK),
            repos=[repo],
            workstream_id=item["workstream_id"],
            part=item["part"],
            db=conn,
        )
        await backlog.link_pr(conn, new_id, repo, opened, None)
        await events.record(
            conn,
            item_id,
            "undo_opened",
            events.OWNER,
            {"repo": repo, "number": number, "undo_number": opened, "undo_card": made},
        )
        await events.record(
            conn,
            new_id,
            "undoes",
            events.OWNER,
            {
                "repo": repo,
                "number": opened,
                "undone_number": number,
                "undone_card": card["id"],
                "was_live": was_live,
            },
        )
    unread = dict.fromkeys(
        ("waiting_since why review additions deletions refused merged_at live undo next").split()
    )
    return made, merging.shape(
        facts
        | unread
        | {
            "card_id": made,
            "number": opened,
            "url": reply.get("url"),
            "title": filed["title"],
            "state": "open",
            "head_sha": reply.get("head_sha"),
            "changes": list(TAKE_BACK),
            "try_it": [],
            "checks": {"state": "running", "passed": 0, "total": 0, "failed": []},
            "undoes": {"number": number, "was_live": was_live},
            "mergeable": None,
            "protected": False,
            "not_live": False,
            "age_s": 0,
        }
    )


async def undo(card_id: str) -> tuple[bool, dict[str, Any]]:
    """The view of the card that takes this merge back, and whether this call made it."""
    card, cards = await merging.read_card(card_id)
    repo, number = card["pr"]["repo"], int(card["pr"]["number"])
    fallback = None
    async with _lock(repo, number):
        history = await events.history(merging.uuid_of(card_id))
        made = merging.undo_card(events.latest_of(history, repo, number))
        filed = made and await backlog.get_item(merging.uuid_of(made))
        if not filed:
            made, fallback = await _take_back(card, cards)
        elif filed["status"] in store.OFF_BOARD:
            await backlog.update_item(filed["id"], status="new")
    if fallback is None:
        return False, await merging.view(made)
    try:
        async with asyncio.timeout(merging.PRESS_VIEW_S):
            return True, await merging.view(made)
    except Exception:
        logger.warning("The view of the new undo card %s failed", made, exc_info=True)
        return True, fallback
