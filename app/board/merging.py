"""Merging a card's pull request from the console: what is read, and the view of it."""

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from app.backlog import store as backlog
from app.board import events, merge_view, prs, service, store, waits
from app.config import settings
from app.http_client import get_client
from app.sessions import store as sessions

logger = logging.getLogger(__name__)

FOLLOW_FOR = timedelta(days=3)
NO_DEPLOY_AFTER = timedelta(minutes=10)

_VIEW = (
    "card_id repo number url title project part waiting_since state head_sha changes try_it why "
    "review checks additions deletions refused deploys merged_at live undo undoes next left"
).split()


class NotFound(LookupError):
    """No card of that id with a pull request."""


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
    if found is None or (found[0] == "no_deploy" and "not_live" in words):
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
    checks = prs.checks(await _ask("get", f"{repo}/ci", params={"sha": head}) if head else None)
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
    } | await _queue(card, cards, homes)
    found["checks"]["state"] = merge_view.check_state(found)
    return found


async def view(card_id: str) -> dict[str, Any]:
    card, cards = await _card(card_id)
    return _shape(await _facts(card, cards))
