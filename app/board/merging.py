"""Merging a card's pull request from the console: what is read, and the view of it."""

import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from app.backlog import store as backlog
from app.board import events, merge_view, prs, service, store, waits
from app.config import settings
from app.db import get_pool
from app.http_client import get_client
from app.jobs import store as jobs
from app.sessions import store as sessions

logger = logging.getLogger(__name__)

FOLLOW_FOR = timedelta(days=3)
NO_DEPLOY_AFTER = timedelta(minutes=10)
FOLLOWS_PER_PASS = 10
PRESS_TIMEOUT_S = 40.0
TAKE_BACK = ("Only this change is removed.", "Anything merged since stays.")
_TITLE_MAX = 72
DEPLOYS_ASKED_EVERY_S = 3600
_asked: dict[tuple[str, str | None], tuple[float, bool | None]] = {}

_VIEW = (
    "card_id repo number url title project part waiting_since state head_sha changes try_it why "
    "review checks additions deletions refused deploys merged_at live undo undoes next left"
).split()


class NotFound(LookupError):
    """No card of that id with a pull request."""


class Refusal(Exception):
    """A press that did not do what it asked, as the status and detail the console reads."""

    def __init__(
        self,
        status: int,
        code: str,
        reason: str | None = None,
        view: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code)
        self.status = status
        self.detail: dict[str, Any] = {"code": code}
        if reason is not None:
            self.detail["reason"] = reason
        if view is not None:
            self.detail["view"] = view


class GatewayError(Exception):
    """The gateway did not give an answer to work with."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _reason(resp: httpx.Response) -> str:
    try:
        detail = resp.json()["detail"]
    except (ValueError, KeyError, TypeError):
        detail = resp.text
    return str(detail)[:300]


async def _ask(verb: str, path: str, *, timeout: float = 30.0, **kwargs: Any) -> Any:
    try:
        resp = await getattr(get_client(), verb)(
            f"{settings.gateway_url}/github/repos/{path}",
            headers={"X-API-Key": settings.gateway_api_key},
            timeout=timeout,
            **kwargs,
        )
    except httpx.HTTPError as e:
        raise GatewayError(f"the gateway is unreachable: {e}") from e
    if resp.status_code >= 400:
        raise GatewayError(_reason(resp), resp.status_code)
    try:
        return resp.json()
    except ValueError as e:
        raise GatewayError("the gateway's answer could not be read", resp.status_code) from e


async def _pull(repo: str, number: int) -> dict[str, Any]:
    found = await _ask("get", f"{repo}/pulls/{number}")
    if not isinstance(found, dict) or "state" not in found:
        raise GatewayError("the gateway's answer is not a pull request")
    return found


async def _deploys(repo: str, base: str | None, sha: str | None = None) -> dict[str, Any] | None:
    params = {key: value for key, value in (("branch", base), ("sha", sha)) if value}
    try:
        found = await _ask("get", f"{repo}/deploys", params=params)
    except GatewayError:
        logger.warning("Deploys of %s could not be read", repo, exc_info=True)
        return None
    return found if isinstance(found, dict) else None


async def _by_itself(repo: str, base: str | None) -> bool | None:
    """Whether the repo goes live by itself, asked at most once every DEPLOYS_ASKED_EVERY_S."""
    about = (repo.lower(), base)
    asked, known = _asked.get(about, (None, None))
    if asked is None or time.monotonic() - asked >= DEPLOYS_ASKED_EVERY_S:
        _asked[about] = time.monotonic(), known
        found = (await _deploys(repo, base) or {}).get("by_itself")
        known = found if isinstance(found, bool) else known
        _asked[about] = time.monotonic(), known
    return known


async def snapshot_flags(repo: str, number: int, pr: dict[str, Any]) -> list[str]:
    """What the board keeps about a pull request for a merge wait's `look` and `by_hand`."""
    flags = []
    if merge_view.is_protected(pr.get("body")):
        flags.append("protected")
    if pr.get("mergeable") is False:
        flags.append("conflict")
    try:
        if await events.is_undo(repo, number):
            flags.append("undo")
        if await _by_itself(repo, pr.get("base")) is False:
            flags.append("by_hand")
    except Exception:
        logger.warning("Flags of %s#%s are incomplete", repo, number, exc_info=True)
    return flags


def _item_id(card_id: str) -> uuid.UUID:
    kind, _, raw = card_id.partition(":")
    try:
        if kind == "item":
            return uuid.UUID(raw)
    except ValueError:
        pass
    raise NotFound("no card with a pull request")


async def _card(card_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The card with this id, and every card it was read with."""
    _item_id(card_id)
    cards = await service.cards(all_done=True)
    card = next((c for c in cards if c["id"] == card_id), None)
    if card is None or not card["pr"]:
        raise NotFound("no card with a pull request")
    return card, cards


def _decide(reply: dict[str, Any] | None, age: timedelta) -> tuple[str, dict[str, Any]] | None:
    """The word a /deploys reply gives for a merge this old; None while it is not known."""
    state = (reply or {}).get("state")
    if state == "live":
        return "went_live", {"at": reply.get("at")}
    if state == "failed":
        return "not_live", {"url": reply.get("url")}
    if state != "none":
        return None
    by_itself = reply.get("by_itself")
    if by_itself is False or (by_itself is True and age >= NO_DEPLOY_AFTER):
        return "no_deploy", {}
    return None


async def _record_word(
    merge: dict[str, Any], words: dict[str, Any], reply: dict[str, Any] | None
) -> None:
    """Record what became of a merge made here, once it is known."""
    if "went_live" in words or "no_deploy" in words:
        return
    found = _decide(reply, datetime.now(UTC) - merge["at"])
    if found is None or found[0] in words or (found[0] == "no_deploy" and "not_live" in words):
        return
    kind, detail = found
    about = {"repo": merge["detail"]["repo"], "number": merge["detail"]["number"]}
    await events.record_once(merge["item_id"], kind, events.SERVER_ACTOR, about | detail)


def _as_live(kind: str, detail: dict[str, Any]) -> dict[str, Any]:
    state = {"went_live": "live", "not_live": "failed", "no_deploy": "none"}[kind]
    return {"state": state, "at": detail.get("at"), "url": detail.get("url")}


async def _live(
    item_id: uuid.UUID,
    rows: dict[str, Any],
    reply: dict[str, Any] | None,
    merged_at: datetime | None,
) -> dict[str, Any]:
    """The merged view's `live`, recording a followed merge's word on the way."""
    now = datetime.now(UTC)
    merge = rows.get("merged_here")
    if merge and now - merge["at"] < FOLLOW_FOR:
        try:
            await _record_word(merge | {"item_id": item_id}, rows, reply)
        except Exception:
            logger.exception("What became of %s's merge was not recorded", item_id)
    for kind in ("went_live", "no_deploy"):
        if kind in rows:
            return _as_live(kind, rows[kind]["detail"])
    since = merge["at"] if merge else merged_at
    found = _decide(reply, now - since if since else timedelta(0))
    if "not_live" in rows and (found is None or found[0] != "went_live"):
        found = "not_live", rows["not_live"]["detail"]
    return _as_live(*found) if found else {"state": "waiting", "at": None, "url": None}


def _shape(facts: dict[str, Any]) -> dict[str, Any]:
    """The view the console reads, from the facts."""
    why_not = merge_view.blocked(facts)
    return {key: facts[key] for key in _VIEW} | {
        "warnings": merge_view.warnings(facts),
        "can_merge": facts["state"] == "open" and why_not is None and bool(facts["head_sha"]),
        "blocked": why_not,
    }


def _title(card: dict[str, Any]) -> str:
    return card["short"] or card["title"]


async def _queue(
    card: dict[str, Any], cards: list[dict[str, Any]], homes: dict[str, dict[str, str]]
) -> dict[str, Any]:
    """`waiting_since`, `next` and `left`."""
    turned: dict[uuid.UUID, datetime] = {}
    await store.last_moves(turned)

    def since(found: dict[str, Any]) -> datetime:
        return turned.get(_item_id(found["id"])) or found["updated_at"]

    def project(found: dict[str, Any]) -> str | None:
        return (homes.get(found.get("workstream_id")) or {}).get("slug")

    others = [
        c
        for c in cards
        if c["id"] != card["id"]
        and c["kind"] == "item"
        and waits.kind(c) == "merge"
        and not c["not_live"]
    ]
    clean = [c for c in others if c["merges"] and c["pr"]["fetched_at"] and not waits.look(c)]
    mine = project(card)
    first = min(clean, key=lambda c: (mine is None or project(c) != mine, since(c)), default=None)
    left = len(others)
    return {
        "waiting_since": since(card).isoformat() if waits.kind(card) == "merge" else None,
        "next": first and {"card_id": first["id"], "title": _title(first), "left": left},
        "left": left,
    }


async def _facts(card: dict[str, Any], cards: list[dict[str, Any]]) -> dict[str, Any]:
    """The view's keys and what its warnings are worked out from, read fresh from GitHub."""
    repo, number = card["pr"]["repo"], int(card["pr"]["number"])
    item_id = _item_id(card["id"])
    pr = await _pull(repo, number)
    state, head = prs.state(pr), prs.head_sha(pr)
    ci = await _ask("get", f"{repo}/ci", params={"sha": head}) if head else None
    checks = prs.checks(ci)
    review = prs.stricter(
        prs.review(await store.latest_review(repo, number)), prs.body_review(pr.get("body"))
    )
    rows = events.latest_of(await events.history(item_id), repo, number)
    merged = state == "merged"
    merge = rows.get("merged_here")
    sha = (
        ((merge or {}).get("detail", {}).get("sha") or pr.get("merge_commit_sha"))
        if merged
        else None
    )
    reply = await _deploys(repo, pr.get("base"), sha)
    live = None
    if merged:
        by_hand = {"state": "none", "by_itself": False}
        known = reply if sha else by_hand if (reply or {}).get("by_itself") is False else None
        live = await _live(item_id, rows, known, prs.parse_time(pr.get("merged_at")))
    undo = (rows.get("undo_opened") or {}).get("detail", {}).get("undo_card")
    undone = service.merged_pr(next((c for c in cards if c["id"] == undo), None))
    taken = (rows.get("undoes") or {}).get("detail")
    refused = (rows.get("merge_refused") or {}).get("detail")
    created = prs.parse_time(pr.get("created_at"))
    age = (datetime.now(UTC) - created).total_seconds() if created else None
    homes = await sessions.projects_by_workstream()
    home = homes.get(card.get("workstream_id"))
    item = await backlog.get_item(item_id)
    found = {
        "card_id": card["id"],
        "repo": repo,
        "number": number,
        "url": card["pr"]["url"],
        "title": _title(card),
        "project": {"slug": home["slug"], "name": home["title"]} if home else None,
        "part": card["part"],
        "state": state,
        "head_sha": head,
        "changes": merge_view.changes(pr.get("body")),
        "try_it": merge_view.try_it(pr.get("body")),
        "why": (item or {}).get("why") or None,
        "review": review
        and {"verdict": review["verdict"], "by": merge_view.reviewer(review["source"])},
        "checks": {
            "state": checks["state"],
            "passed": checks["passed"],
            "total": checks["total"],
            "failed": prs.failed_runs(checks),
        },
        "additions": pr.get("additions"),
        "deletions": pr.get("deletions"),
        "refused": refused["reason"]
        if refused and state == "open" and refused.get("head_sha") == head
        else None,
        "deploys": {
            "by_itself": (reply or {}).get("by_itself"),
            "minutes": (reply or {}).get("minutes"),
        },
        "merged_at": pr.get("merged_at") if merged else None,
        "live": live,
        "undo": undo,
        "undoes": taken and {"number": taken["undone_number"], "was_live": bool(taken["was_live"])},
        "mergeable": pr.get("mergeable"),
        "protected": merge_view.is_protected(pr.get("body")),
        "not_live": bool(live and live["state"] == "failed" and not undone),
        "age_s": age,
        "base": pr.get("base"),
        "_pull": pr,
        "_checks": checks,
        "_review": review,
    } | await _queue(card, cards, homes)
    found["checks"]["state"] = merge_view.check_state(found)
    return found


async def view(card_id: str) -> dict[str, Any]:
    card, cards = await _card(card_id)
    return _shape(await _facts(card, cards))


async def _follow(words: dict[str, Any]) -> None:
    merge = words["merged_here"]
    detail = merge["detail"]
    repo = detail["repo"]
    sha = detail.get("sha") or (await _pull(repo, detail["number"])).get("merge_commit_sha")
    if sha:
        await _record_word(merge, words, await _deploys(repo, detail.get("base"), sha))


async def follow() -> None:
    """Ask what became of each merge made here lately that has no final word."""
    cutoff = datetime.now(UTC) - FOLLOW_FOR
    merges: dict[tuple, dict[str, Any]] = {}
    for row in await events.merge_rows(since=cutoff):
        if row["at"] > cutoff:
            detail = row["detail"]
            about = (row["item_id"], str(detail.get("repo")).lower(), str(detail.get("number")))
            merges.setdefault(about, {})[row["kind"]] = row
    pending = [
        words
        for words in merges.values()
        if "merged_here" in words and not words.keys() & {"went_live", "no_deploy"}
    ]
    pending.sort(key=lambda words: ("not_live" in words, words["merged_here"]["at"]))
    for words in pending[:FOLLOWS_PER_PASS]:
        try:
            await _follow(words)
        except Exception:
            logger.exception("Following card %s failed", words["merged_here"]["item_id"])


@asynccontextmanager
async def _locked(key: str) -> AsyncIterator[Any]:
    """A transaction holding this advisory lock, so two presses at once act once."""
    async with get_pool().acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", key)
        yield conn


async def _look(repo: str, number: int) -> dict[str, Any] | None:
    try:
        return await _pull(repo, number)
    except Exception:
        logger.warning("%s#%s could not be looked at", repo, number, exc_info=True)
        return None


def _seen_merge(pr: dict[str, Any] | None, head_sha: str) -> tuple[str, str | None]:
    """What a merge call with no success did, from one more look at the pull request."""
    if pr is None:
        raise Refusal(502, "unknown")
    if prs.state(pr) != "merged":
        raise Refusal(502, "not_merged")
    if prs.head_sha(pr) != head_sha:
        raise Refusal(502, "unknown")
    return "merged", pr.get("merge_commit_sha")


async def _send(repo: str, number: int, head_sha: str) -> tuple[str, str | None]:
    """Merge that commit: ("merged", merge commit) or ("refused", GitHub's reason)."""
    try:
        reply = await _ask(
            "put",
            f"{repo}/pulls/{number}/merge",
            json={"sha": head_sha},
            timeout=PRESS_TIMEOUT_S,
        )
    except Exception as e:
        logger.warning("Merge of %s#%s gave no success", repo, number, exc_info=True)
        status = e.status if isinstance(e, GatewayError) else None
        if status is None or status >= 500:
            return _seen_merge(await _look(repo, number), head_sha)
        if status < 400:
            return "merged", None
        if status != 409:
            raise Refusal(502, "not_merged") from e
        again = await _look(repo, number)
        if again and prs.state(again) == "merged":
            return _seen_merge(again, head_sha)
        return "refused", str(e)
    return "merged", reply.get("sha") if isinstance(reply, dict) else None


def _check(facts: dict[str, Any], head_sha: str) -> None:
    if facts["head_sha"] != head_sha:
        reason = "the pull request has another commit now"
        raise Refusal(409, "changed", reason, _shape(facts))
    if why := merge_view.blocked(facts):
        raise Refusal(409, "blocked", why, _shape(facts))


async def _store_merge(card: dict[str, Any], facts: dict[str, Any]) -> None:
    """What follows a merge made here; a failure never takes the merge back."""
    repo, number = facts["repo"], facts["number"]

    async def snapshot() -> None:
        pr = facts["_pull"] | (await _look(repo, number) or {})
        pr |= {"state": "closed", "merged": True}
        pr["merged_at"] = pr.get("merged_at") or datetime.now(UTC).isoformat()
        checks = facts["_checks"] | {"flags": await snapshot_flags(repo, number, pr)}
        found = prs.snapshot(pr, checks, facts["_review"])
        await store.save_pr_snapshot(prs.key(repo, number), found)

    async def close() -> None:
        await backlog.close_for_merged_pr(repo, number)

    async def settle() -> None:
        if card["job_id"]:
            await jobs.update_outcome(uuid.UUID(card["job_id"]), None, {"ci_state": "merged"})

    for step in (snapshot, close, settle):
        try:
            await step()
        except Exception:
            logger.exception("%s#%s merged; %s failed", repo, number, step.__name__)


async def _merged_view(card_id: str, facts: dict[str, Any]) -> dict[str, Any]:
    """The view after a merge, made from the last read when GitHub cannot be read again."""
    try:
        found = await view(card_id)
        if found["state"] == "merged":
            return found
    except Exception:
        logger.warning("The view of %s after its merge failed", card_id, exc_info=True)
    return _shape(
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
    """Merge the commit that was shown, or raise a Refusal saying why nothing is known merged."""
    card, cards = await _card(card_id)
    repo, number = card["pr"]["repo"], int(card["pr"]["number"])
    about = {"repo": repo, "number": number, "head_sha": head_sha}
    outcome, extra = "", None
    try:
        async with _locked(f"merge:{repo.lower()}#{number}") as conn:
            try:
                facts = await _facts(card, cards)
            except GatewayError as e:
                raise Refusal(502, "not_merged") from e
            if facts["state"] == "merged":
                outcome = "already"
            else:
                _check(facts, head_sha)
                outcome, extra = await _send(repo, number, head_sha)
            if outcome == "merged":
                detail = about | {"sha": extra, "base": facts["base"]}
                await events.record(conn, _item_id(card_id), "merged_here", events.OWNER, detail)
            elif outcome == "refused":
                detail = about | {"reason": extra}
                await events.record(conn, _item_id(card_id), "merge_refused", events.OWNER, detail)
    except Exception:
        if outcome != "merged":
            raise
        logger.exception("%s#%s merged, and recording it failed", repo, number)
    if outcome == "refused":
        raise Refusal(409, "refused", extra, _shape(facts | {"refused": extra}))
    if outcome == "merged":
        await _store_merge(card, facts)
    return await _merged_view(card_id, facts)


async def _take_back(
    conn: Any, card: dict[str, Any], cards: list[dict[str, Any]]
) -> tuple[str, dict[str, Any]]:
    """File the undo card and open its revert in one transaction; its id and a view of it."""
    facts = await _facts(card, cards)
    if facts["state"] != "merged":
        raise Refusal(409, "not_merged", "the pull request is not merged")
    repo, number, title = facts["repo"], facts["number"], facts["title"]
    item_id = _item_id(card["id"])
    item = await backlog.get_item(item_id)
    filed = await backlog.create_item(
        type_="planned",
        title=f"Take back: {title}",
        source="console",
        summary=" ".join(TAKE_BACK),
        repos=[repo],
        workstream_id=item["workstream_id"],
        part=item["part"],
        db=conn,
    )
    made = f"item:{filed['id']}"
    body = "\n".join(
        [
            "## Summary",
            *(f"- {line}" for line in TAKE_BACK),
            "",
            f"Reverts #{number}",
            "",
            "Kind: fix",
            f"Card: {str(filed['id'])[:8]}",
        ]
    )
    try:
        reply = await _ask(
            "post",
            f"{repo}/pulls/{number}/revert",
            json={"title": f"revert: {title}"[:_TITLE_MAX], "body": body},
            timeout=PRESS_TIMEOUT_S,
        )
    except GatewayError as e:
        if e.status == 409:
            raise Refusal(409, "refused", str(e)) from e
        raise
    opened = reply.get("number") if isinstance(reply, dict) else None
    if not isinstance(opened, int):
        raise GatewayError("the gateway named no pull request")
    await backlog.link_pr(conn, filed["id"], repo, opened, None)
    was_live = bool(facts["live"] and facts["live"]["state"] == "live")
    await events.record(
        conn,
        item_id,
        "undo_opened",
        events.OWNER,
        {"repo": repo, "number": number, "undo_number": opened, "undo_card": made},
    )
    await events.record(
        conn,
        filed["id"],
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
    return made, _shape(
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
    card, cards = await _card(card_id)
    repo, number = card["pr"]["repo"], int(card["pr"]["number"])
    fallback = None
    async with _locked(f"undo:{repo.lower()}#{number}") as conn:
        rows = events.latest_of(await events.history(_item_id(card_id)), repo, number)
        made = (rows.get("undo_opened") or {}).get("detail", {}).get("undo_card")
        if not any(c["id"] == made for c in await service.cards(all_done=True)):
            made, fallback = await _take_back(conn, card, cards)
    try:
        return fallback is not None, await view(made)
    except Exception:
        if fallback is None:
            raise
        logger.warning("The view of the new undo card %s failed", made, exc_info=True)
        return True, fallback
