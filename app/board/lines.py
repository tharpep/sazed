"""A project's three lines (landed, half done, next), worked out from what its read loaded."""

import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

LOCAL = ZoneInfo("America/New_York")
BURST = timedelta(days=7)
LEAST = 5
FRESH = timedelta(days=2)

_IMPACT = {"high": 0, "medium": 1, "low": 3}
_EFFORT = {"S": 0, "M": 1, "L": 2}
_KINDS = ("yours", "fix", "review", "draft", "begun", "part", "shut")
_UNFINISHED = _KINDS[:5]
_JOB_BUSY = ("queued", "running", "paused")
_STEP_ORDER = ("needs_me", "in_flight", "next", "planned", "done", "blocked")
_NEVER = datetime.min.replace(tzinfo=UTC)

_TAG = re.compile(r"<[^>]*>")
_BRACKETS = re.compile(r"\s*\([^)]*\)")
_LABEL = re.compile(r"\b(slice|part|phase|step)\s*\d|\b[SL]\d+\b", re.IGNORECASE | re.ASCII)
_NUMBERED = re.compile(r"^[SL]\d+\.\s*")
_COLON = re.compile(r"^([^:]{1,60}):\s+(.+)$")
_JOINT = re.compile(r", | so | and | with | before | because | when |; ")
_HAND = re.compile(r"hand steps?", re.IGNORECASE)


def trim(title: str, project: str) -> str:
    """A readable line from a card or step title, by code alone."""
    s = _NUMBERED.sub("", _BRACKETS.sub("", _TAG.sub("", title)).strip())
    while found := _COLON.match(s):
        head, tail = found.groups()
        if head.lower() == project.lower() or _LABEL.search(head):
            s = tail
            continue
        s = tail if len(head.split(" ")) <= 2 and "," not in tail else head
        break
    if len(s) > 56:
        cuts = [m.start() for m in _JOINT.finditer(s) if 24 <= m.start() <= 56]
        if cuts:
            s = s[: cuts[-1]]
    s = s or title
    return s[:1].upper() + s[1:]


def _is_hand(card: dict[str, Any]) -> bool:
    return bool(_HAND.fullmatch(card["title"]))


def _name(card: dict[str, Any], project: str) -> str:
    if _is_hand(card):
        return "Things only you can do"
    return card.get("short") or trim(card["title"], project)


def _day(moment: datetime) -> str | None:
    return None if moment == _NEVER else moment.astimezone(LOCAL).date().isoformat()


def _impact(card: dict[str, Any]) -> int:
    return _IMPACT.get(card.get("impact"), 2)


def _rank(card: dict[str, Any]) -> int:
    return 999 if card.get("rank") is None else card["rank"]


def _verdict(card: dict[str, Any]) -> str:
    return ((card.get("pr") or {}).get("review") or {}).get("verdict") or ""


def _approved(card: dict[str, Any]) -> bool:
    approval = card.get("plan_approval")
    return bool(approval) and not approval.get("changed_since")


def _kind(card: dict[str, Any]) -> str:
    """How far a started card got; "yours" waits for Pryce."""
    pr = card.get("pr")
    if card["stage"] == "needs_me":
        return "yours"
    if not pr or card.get("job_status") in _JOB_BUSY:
        return "begun"
    if pr["state"] in ("merged", "closed"):
        return "part" if pr["state"] == "merged" else "shut"
    if pr["state"] == "draft":
        return "draft"
    checks = (pr.get("checks") or {}).get("state")
    verdict = _verdict(card)
    if checks == "failing" or verdict == "request_changes":
        return "fix"
    return "yours" if verdict.startswith("approve") and checks != "running" else "review"


def _mergeable(card: dict[str, Any]) -> bool:
    if card["stage"] == "needs_me" and card.get("next") != "Ready to merge":
        return False
    pr = card.get("pr") or {}
    checks = (pr.get("checks") or {}).get("state")
    return pr.get("state") == "open" and checks != "failing" and _verdict(card) != "request_changes"


def _moved(card: dict[str, Any]) -> datetime:
    """The card's last real move, or later when a session working on it was heard from."""
    link = card.get("session_link") or {}
    heard = link.get("last_heard_at") if link.get("session_status") == "running" else None
    return max(card.get("moved_at") or card.get("updated_at") or _NEVER, heard or _NEVER)


def _still(card: dict[str, Any], now: datetime) -> bool:
    return now - _moved(card) > FRESH


def _ready_act(card: dict[str, Any]) -> str:
    if _is_hand(card):
        return "hand"
    if _approved(card):
        return "start"
    return "plan" if card.get("plan_id") else "ask"


def _landed(
    cards: list[dict[str, Any]], steps: list[dict[str, Any]], project: str
) -> dict[str, Any] | None:
    done = sorted(
        (
            c
            for c in cards
            if c["stage"] == "done"
            and c.get("done_at")
            and (c.get("pr") or {}).get("state") != "closed"
        ),
        key=lambda c: c["done_at"],
        reverse=True,
    )
    if done:
        burst = [c for c in done if done[0]["done_at"] - c["done_at"] <= BURST]
        counted = done[: max(len(burst), LEAST)]
        top = min(burst, key=lambda c: (_impact(c), -c["done_at"].timestamp()))
        return {
            "text": _name(top, project),
            "card_id": top["id"],
            "count": len(counted),
            "from": _day(counted[-1]["done_at"]),
            "to": _day(counted[0]["done_at"]),
        }
    closed = [w for w in steps if w["state"] == "done"]
    if not closed:
        return None
    step = max(closed, key=lambda w: w["position"])
    return {
        "text": trim(step["title"], project),
        "card_id": None,
        "count": 0,
        "from": None,
        "to": None,
    }


def _next(
    cards: list[dict[str, Any]],
    steps: list[dict[str, Any]],
    road: Sequence[str],
    now: datetime,
) -> tuple[str, dict[str, Any] | None, dict[str, Any] | None]:
    """The act, with its card or its step: the first of the rules that applies."""
    started = [c for c in cards if c["stage"] in ("doing", "needs_me")]

    yours = [c for c in started if _kind(c) == "yours"]
    if yours:
        card = min(
            yours,
            key=lambda c: (not _verdict(c).startswith("approve"), _rank(c), _moved(c)),
        )
        return "merge" if _mergeable(card) else "answer", card, None

    unfinished = [c for c in started if _kind(c) in _UNFINISHED]
    if unfinished and all(_still(c, now) for c in unfinished):
        card = min(
            unfinished,
            key=lambda c: (_KINDS.index(_kind(c)), _impact(c), -_moved(c).timestamp()),
        )
        return "fix" if _kind(card) == "fix" else "resume", card, None

    by_id = {c["id"]: c for c in cards}
    for card_id in road:
        card = by_id.get(card_id)
        if card and card["stage"] == "next":
            return _ready_act(card), card, None

    waiting = [(w, c) for w in steps for c in w["cards"] if c["stage"] == "next"]
    if waiting:
        _, card = min(
            waiting,
            key=lambda pair: (
                pair[0]["status"] == "blocked",
                _rank(pair[1]),
                not _approved(pair[1]),
                _STEP_ORDER.index(pair[0]["status"]),
                _impact(pair[1]),
                _EFFORT.get(pair[1].get("effort"), 1),
                pair[1].get("created_at") or _NEVER,
            ),
        )
        return _ready_act(card), card, None

    over = [c for c in started if _kind(c) not in _UNFINISHED]
    if over:
        return "close", min(over, key=lambda c: _KINDS.index(_kind(c))), None
    if started:
        return "wait", None, None

    unparked = sorted(
        (w for w in steps if w["state"] == "open" and not w.get("parked")),
        key=lambda w: (_STEP_ORDER.index(w["status"]), w["position"]),
    )
    for step in unparked:
        if step["cards"] and all(c["stage"] == "done" for c in step["cards"]):
            return "close_step", None, step
    if unparked:
        return "split", None, unparked[0]
    holding = [w for w in steps if w.get("parked")]
    if holding:
        return "unpark", None, holding[0] if len(holding) == 1 else None
    return "finish", None, None


def _half(
    cards: list[dict[str, Any]], skip: dict[str, Any] | None, project: str, now: datetime
) -> dict[str, Any] | None:
    started = [c for c in cards if c["stage"] in ("doing", "needs_me") and c is not skip]
    if not started:
        return None
    moving = [
        c for c in started if _kind(c) in _UNFINISHED and _kind(c) != "yours" and not _still(c, now)
    ]
    top = min(
        started,
        key=lambda c: (
            0 if _kind(c) == "yours" else 1 if c in moving else 2,
            _KINDS.index(_kind(c)),
            _impact(c),
            -_moved(c).timestamp(),
        ),
    )
    return {
        "text": _name(top, project),
        "card_id": top["id"],
        "count": len(started),
        "moving": len(moving),
        "state": "moving" if moving else "yours" if _kind(top) == "yours" else "stopped",
        "since": _day(max(map(_moved, started))),
    }


def _group(project: dict[str, Any], act: str, half: dict[str, Any] | None) -> str:
    if project["state"] != "active" or project["tier"] == "parked":
        return "rest"
    if act in ("merge", "answer", "hand"):
        return "you"
    if half and half["moving"]:
        return "moving"
    return "stopped" if half or act in ("fix", "resume") else "open"


def lines(project: dict[str, Any], now: datetime, road: Sequence[str] = ()) -> dict[str, Any]:
    """The `lines` of a rolled-up project whose steps still hold their cards; `road` is the card
    ids of its map's road, in order."""
    steps = project["workstreams"]
    live = [w for w in steps if w["state"] != "dropped"]
    cards = [c for w in live for c in w["cards"]]
    title = project["title"]
    act, card, step = _next(cards, live, road, now) if steps else ("split", None, None)
    if act == "unpark":
        parked = sum(w.get("parked", 0) for w in live)
        text = f"{parked} parked card{'' if parked == 1 else 's'}"
    elif card:
        text = _name(card, title)
    elif step:
        text = trim(step["title"], title)
    else:
        text = {"wait": "It is moving", "split": "No steps yet", "finish": "Nothing left"}[act]
    half = _half(cards, card, title, now)
    return {
        "group": _group(project, act, half),
        "landed": _landed([c for w in steps for c in w["cards"]], steps, title),
        "half": half,
        "next": {
            "text": text,
            "act": act,
            "card_id": card["id"] if card else None,
            "workstream_id": step["id"] if step else None,
            "since": _day(_moved(card)) if act in ("merge", "answer", "fix", "resume") else None,
        },
    }
