"""Merging a card's pull request from the console: its view, and following the merge live."""

import logging
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from app.backlog import store as backlog
from app.board import events, merge_view, prs, service, store, waits
from app.config import settings
from app.http_client import get_client
from app.jobs import store as jobs
from app.sessions import store as sessions

logger = logging.getLogger(__name__)

FOLLOW_FOR = timedelta(days=7)
ADOPT_FOR = timedelta(hours=1)
SENDING_FOR = timedelta(seconds=90)
NO_DEPLOY_AFTER = timedelta(minutes=10)
FOLLOWS_PER_PASS = 10
PRESS_READS_S = 15.0
PRESS_MERGE_S = 40.0
PRESS_LOOK_S = 4.0
PRESS_VIEW_S = 4.0
DEPLOYS_ASKED_EVERY_S = 3600
DEPLOYS_RETRY_S = 300
_asked: dict[tuple[str, str | None], tuple[float, bool | None]] = {}
_followed: dict[tuple, float] = {}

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


async def ask(verb: str, path: str, *, timeout: float = 30.0, **kwargs: Any) -> Any:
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


async def pull(repo: str, number: int) -> dict[str, Any]:
    found = await ask("get", f"{repo}/pulls/{number}")
    if not isinstance(found, dict) or "state" not in found:
        raise GatewayError("the gateway's answer is not a pull request")
    return found


async def _deploys(repo: str, base: str | None, sha: str | None = None) -> dict[str, Any] | None:
    params = {key: value for key, value in (("branch", base), ("sha", sha)) if value}
    try:
        found = await ask("get", f"{repo}/deploys", params=params)
    except GatewayError:
        logger.warning("Deploys of %s could not be read", repo, exc_info=True)
        return None
    return found if isinstance(found, dict) else None


async def _by_itself(repo: str, base: str | None) -> bool | None:
    """Whether the repo goes live by itself, as last read; a failed read is retried sooner."""
    about = (repo.lower(), base)
    due, known = _asked.get(about, (0.0, None))
    if time.monotonic() >= due:
        _asked[about] = time.monotonic() + DEPLOYS_RETRY_S, known
        found = (await _deploys(repo, base) or {}).get("by_itself")
        if isinstance(found, bool):
            known = found
            _asked[about] = time.monotonic() + DEPLOYS_ASKED_EVERY_S, known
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


def uuid_of(card_id: str) -> uuid.UUID:
    kind, _, raw = card_id.partition(":")
    try:
        if kind == "item":
            return uuid.UUID(raw)
    except ValueError:
        pass
    raise NotFound("no card with a pull request")


async def read_card(card_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The card with this id, and every card it was read with."""
    uuid_of(card_id)
    cards = await service.cards(all_done=True)
    card = next((c for c in cards if c["id"] == card_id), None)
    if card is None or not card["pr"]:
        raise NotFound("no card with a pull request")
    return card, cards


def undo_card(rows: dict[str, Any]) -> str | None:
    return (rows.get("undo_opened") or {}).get("detail", {}).get("undo_card")


def _unanswered(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One pull request's `merge_sent` rows that no refusal or `merge_unsent` answered."""
    sent: dict[str | None, list[dict[str, Any]]] = {}
    for row in rows:
        head = row["detail"].get("head_sha")
        if row["kind"] == "merge_sent":
            sent.setdefault(head, []).append(row)
        elif row["kind"] in events.SEND_KINDS and sent.get(head):
            sent[head].pop()
    return [row for found in sent.values() for row in found]


async def is_sending(card: dict[str, Any]) -> bool:
    """Whether a merge of this card was sent and nothing ever answered it."""
    history = await events.history(uuid_of(card["id"]))
    return bool(_unanswered(events.of_pull(history, card["pr"]["repo"], int(card["pr"]["number"]))))


async def close_card(repo: str, number: int, job_id: Any) -> None:
    """Close the merged card and settle its worker job; a failure never takes the merge back."""

    async def close() -> None:
        await backlog.close_for_merged_pr(repo, number)

    async def settle() -> None:
        if job_id:
            await jobs.update_outcome(uuid.UUID(str(job_id)), None, {"ci_state": "merged"})

    for step in (close, settle):
        try:
            await step()
        except Exception:
            logger.exception("%s#%s merged; %s failed", repo, number, step.__name__)


async def _last_job(item_id: uuid.UUID) -> Any:
    """The job at the end of this item's chain, as its card shows it."""
    try:
        return (await read_card(f"item:{item_id}"))[0]["job_id"]
    except Exception:
        logger.exception("The job behind %s could not be read", item_id)
        return None


async def _adopt(
    item_id: uuid.UUID, repo: str, number: int, rows: list[dict[str, Any]], pr: dict[str, Any]
) -> dict[str, Any] | None:
    """Record as `merged_here` a merge sent from here and only now found on GitHub."""
    head = prs.head_sha(pr)
    sends = [r for r in _unanswered(rows) if r["detail"].get("head_sha") == head]
    if prs.state(pr) != "merged" or not sends:
        return None
    at = prs.parse_time(pr.get("merged_at")) or datetime.now(UTC)
    detail = {
        "repo": repo,
        "number": number,
        "head_sha": head,
        "sha": pr.get("merge_commit_sha"),
        "base": sends[-1]["detail"].get("base") or pr.get("base"),
    }
    await events.record_once(item_id, "merged_here", events.OWNER, detail, at)
    await close_card(repo, number, await _last_job(item_id))
    return {"at": at, "kind": "merged_here", "detail": detail}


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
        return "no_deploy", {"by_itself": by_itself}
    return None


def _over(words: dict[str, Any]) -> bool:
    """Whether what became of a merge is settled for good."""
    quiet = words.get("no_deploy")
    return "went_live" in words or bool(quiet and quiet["detail"].get("by_itself") is False)


async def _record_word(
    item_id: uuid.UUID,
    merge: dict[str, Any],
    words: dict[str, Any],
    reply: dict[str, Any] | None,
) -> tuple[str, dict[str, Any]] | None:
    """Record what became of a merge made here, once it is known; the word if it is new."""
    if _over(words):
        return None
    found = _decide(reply, datetime.now(UTC) - merge["at"])
    if found is None or found[0] in words or (found[0] == "no_deploy" and "not_live" in words):
        return None
    kind, detail = found
    about = {"repo": merge["detail"]["repo"], "number": merge["detail"]["number"]}
    await events.record_once(item_id, kind, events.SERVER_ACTOR, about | detail)
    return found


async def _undone(repo: str, rows: dict[str, Any]) -> bool:
    """Whether the pull request taking this merge back is merged, or cannot be ruled out."""
    undo = (rows.get("undo_opened") or {}).get("detail")
    if not undo:
        return False
    theirs = await events.history(uuid_of(undo["undo_card"]))
    if "merged_here" in events.latest_of(theirs, repo, undo["undo_number"]):
        return True
    try:
        return prs.state(await pull(repo, undo["undo_number"])) == "merged"
    except GatewayError:
        return True


async def _merge_deploys(detail: dict[str, Any], rows: dict[str, Any]) -> dict[str, Any] | None:
    """`/deploys` for a merge; None once it is undone, as the undo's deploy would speak for it."""
    repo = detail["repo"]
    sha = detail.get("sha") or (await pull(repo, detail["number"])).get("merge_commit_sha")
    reply = await _deploys(repo, detail.get("base"), sha) if sha else None
    return None if reply and await _undone(repo, rows) else reply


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
    said = None
    if merge and now - merge["at"] < FOLLOW_FOR:
        try:
            said = await _record_word(item_id, merge, rows, reply)
        except Exception:
            logger.exception("What became of %s's merge was not recorded", item_id)
    if said is None and (row := events.newest_word(rows)):
        said = row["kind"], row["detail"]
    since = merge["at"] if merge else merged_at
    found = _decide(reply, now - since if since else timedelta(0))
    if said is None or (found and found[0] == "went_live" and not _over(rows)):
        said = found
    return _as_live(*said) if said else {"state": "waiting", "at": None, "url": None}


def shape(facts: dict[str, Any]) -> dict[str, Any]:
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
        return turned.get(uuid_of(found["id"])) or found["updated_at"]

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


async def read_facts(card: dict[str, Any], cards: list[dict[str, Any]]) -> dict[str, Any]:
    """The view's keys and what its warnings are worked out from, read fresh from GitHub."""
    repo, number = card["pr"]["repo"], int(card["pr"]["number"])
    item_id = uuid_of(card["id"])
    pr = await pull(repo, number)
    state, head = prs.state(pr), prs.head_sha(pr)
    merged = state == "merged"
    if merged:
        checks = prs.checks(None) | (card["pr"]["checks"] or {})
    else:
        checks = prs.checks(await ask("get", f"{repo}/ci", params={"sha": head}) if head else None)
    review = prs.stricter(
        prs.review(await store.latest_review(repo, number)), prs.body_review(pr.get("body"))
    )
    history = events.of_pull(await events.history(item_id), repo, number)
    if merged and not any(r["kind"] == "merged_here" for r in history):
        if adopted := await _adopt(item_id, repo, number, history, pr):
            history.append(adopted)
    rows = {r["kind"]: r for r in history}
    sends = [r for r in _unanswered(history) if r["detail"].get("head_sha") == head]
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
        if known and await _undone(repo, rows):
            known = None
        live = await _live(item_id, rows, known, prs.parse_time(pr.get("merged_at")))
    undo = undo_card(rows)
    undone = service.merged_pr(next((c for c in cards if c["id"] == undo), None))
    if undone and live and live["state"] == "waiting":
        live = {"state": "none", "at": None, "url": None}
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
        "sending": bool(
            state == "open" and sends and datetime.now(UTC) - sends[-1]["at"] < SENDING_FOR
        ),
        "age_s": age,
        "base": pr.get("base"),
        "_pull": pr,
        "_checks": checks,
        "_review": review,
    } | await _queue(card, cards, homes)
    found["checks"]["state"] = merge_view.check_state(found)
    return found


async def view(card_id: str) -> dict[str, Any]:
    card, cards = await read_card(card_id)
    return shape(await read_facts(card, cards))


async def live_now(card_id: str) -> dict[str, Any]:
    """What a merged card asks again and again, without reading the board once merged from here."""
    item_id = uuid_of(card_id)
    history = await events.history(item_id)
    merge = next((r for r in reversed(history) if r["kind"] == "merged_here"), None)
    if merge is None:
        found = await view(card_id)
        return {"live": found["live"], "undo": found["undo"]}
    detail = merge["detail"]
    rows = events.latest_of(history, detail["repo"], detail["number"])
    reply = None if _over(rows) else await _merge_deploys(detail, rows)
    return {"live": await _live(item_id, rows, reply, merge["at"]), "undo": undo_card(rows)}


async def _follow(item_id: uuid.UUID, rows: list[dict[str, Any]]) -> None:
    repo, number = rows[0]["detail"]["repo"], int(rows[0]["detail"]["number"])
    words = {r["kind"]: r for r in rows}
    merge = words.get("merged_here") or await _adopt(
        item_id, repo, number, rows, await pull(repo, number)
    )
    if merge:
        words["merged_here"] = merge
        reply = await _merge_deploys(merge["detail"], words)
        await _record_word(item_id, merge, words, reply)


async def follow() -> None:
    """Look for merges that landed late, and ask what became of those with no final word."""
    now = datetime.now(UTC)
    found: dict[tuple, list[dict[str, Any]]] = {}
    for row in await events.merge_rows(since=now - FOLLOW_FOR):
        if row["at"] > now - FOLLOW_FOR:
            detail = row["detail"]
            about = (row["item_id"], str(detail.get("repo")).lower(), str(detail.get("number")))
            found.setdefault(about, []).append(row)
    merged = {
        about[1:] for about, rows in found.items() if any(r["kind"] == "merged_here" for r in rows)
    }
    pending = []
    for about, rows in found.items():
        words = {r["kind"]: r for r in rows}
        if "merged_here" in words:
            undo = (words.get("undo_opened") or {}).get("detail", {})
            undone = (about[1], str(undo.get("undo_number"))) in merged
            if not undone and not _over(words):
                pending.append((about, rows))
        elif any(r["at"] > now - ADOPT_FOR for r in _unanswered(rows)):
            pending.append((about, rows))
    pending.sort(
        key=lambda p: (
            any(r["kind"] in events.LIVE_WORDS for r in p[1]),
            _followed.get(p[0], 0.0),
            p[1][0]["at"],
        )
    )
    for about, rows in pending[:FOLLOWS_PER_PASS]:
        _followed[about] = time.monotonic()
        try:
            await _follow(about[0], rows)
        except Exception:
            logger.exception("Following card %s failed", about[0])


async def merge(card_id: str, head_sha: str) -> dict[str, Any]:
    """`merge_press.merge`, under the name its callers use."""
    from app.board import merge_press

    return await merge_press.merge(card_id, head_sha)


async def undo(card_id: str) -> tuple[bool, dict[str, Any]]:
    """`merge_press.undo`, under the name its callers use."""
    from app.board import merge_press

    return await merge_press.undo(card_id)
