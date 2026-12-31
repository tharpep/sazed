"""What waits for Pryce, worked out once per project for the pages that show it. Pure functions."""

import re
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from app.board import merge_view

WAITING = ("merge", "answer", "hand", "say")
HAND_NAME = "Things only you can do"

_HAND = re.compile(r"hand steps?", re.IGNORECASE)


def is_hand(card: Mapping[str, Any]) -> bool:
    return bool(_HAND.fullmatch(card.get("title") or ""))


def _mergeable(card: Mapping[str, Any]) -> bool:
    pr = card.get("pr") or {}
    return (
        card.get("next") == "Ready to merge"
        and pr.get("state") == "open"
        and (pr.get("checks") or {}).get("state") != "failing"
        and (pr.get("review") or {}).get("verdict") != "request_changes"
    )


def look(card: Mapping[str, Any]) -> list[str]:
    """The merge view's warning codes, from what the snapshot knows."""
    if card.get("not_live"):
        return ["not_live"]
    pr = card.get("pr") or {}
    if pr.get("fetched_at") is None:
        return []
    flags = pr.get("flags") or []
    return merge_view.warnings(
        {
            "checks": pr.get("checks"),
            "review": pr.get("review"),
            "additions": pr.get("additions"),
            "mergeable": False if "conflict" in flags else None,
            "protected": "protected" in flags,
            "undoes": "undo" in flags,
        }
    )


def kind(card: Mapping[str, Any]) -> str | None:
    """How one board card waits; "plan" is quieter than the rest, which are `WAITING`."""
    if card["stage"] == "done" and card.get("not_live"):
        return "merge"
    if card["stage"] in ("done", "inbox"):
        return None
    if card["stage"] == "needs_me":
        return "merge" if _mergeable(card) else "answer"
    if is_hand(card):
        return "hand"
    if card.get("next") == "Plan to approve" and card.get("plan_id") and card.get("plan_active"):
        return "plan"
    return None


def stands(card: Mapping[str, Any], step_state: str) -> bool:
    """Whether a card can wait in a step of this state: a dropped step keeps only real asks."""
    return step_state != "dropped" or kind(card) in ("merge", "answer")


def stamped(cards: Iterable[dict[str, Any]], active_plans: set[str]) -> dict[str, dict[str, Any]]:
    """The cards by id, each saying whether its plan is active; copies, so none of it is sent."""
    return {
        c["id"]: c | {"plan_active": bool(c.get("plan_active")) or c.get("plan_id") in active_plans}
        for c in cards
    }


def _entry(wait: str, title: str, since: datetime | None = None, **fields: Any) -> dict[str, Any]:
    return {
        "kind": wait,
        "card_id": None,
        "step": None,
        "part": None,
        "title": title,
        "short": None,
        "text": None,
        "since": since,
        "look": [],
        "by_hand": False,
    } | fields


def _merge_look(card: Mapping[str, Any]) -> dict[str, Any]:
    flags = (card.get("pr") or {}).get("flags") or []
    return {"look": look(card), "by_hand": "by_hand" in flags}


def _order(entry: dict[str, Any]) -> tuple[bool, bool, float]:
    since = entry["since"]
    return entry["kind"] == "plan", since is None, since.timestamp() if since else 0.0


def listed(
    cards: Iterable[Mapping[str, Any]],
    stops: Iterable[Mapping[str, Any]],
    *,
    moved: Mapping[str, datetime],
    step_of: Mapping[str, str | None],
    part_of: Mapping[str, str | None],
) -> list[dict[str, Any]]:
    """One project's `waits`: its cards' and those of its road's asking `stops`, oldest first;
    `moved` is each card's newest move other than a session being heard from."""
    found = [
        _entry(
            wait,
            card.get("title"),
            moved.get(card["id"]) or card.get("updated_at"),
            card_id=card["id"],
            step=step_of.get(card["id"]),
            part=part_of.get(card["id"]),
            short=HAND_NAME if wait == "hand" else card.get("short"),
            **(_merge_look(card) if wait == "merge" else {}),
        )
        for card in cards
        if (wait := kind(card))
    ]
    asked = {e["card_id"] for e in found if e["kind"] != "plan"}
    found += [
        _entry(
            "say",
            stop["title"],
            step=stop["id"],
            part=next(iter(stop["parts"]), None),
            text=stop["needs"],
        )
        for stop in stops
        if not asked.intersection(stop["cards"])
    ]
    found.sort(key=_order)
    return [e | {"since": e["since"].isoformat() if e["since"] else None} for e in found]
