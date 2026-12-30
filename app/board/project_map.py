"""A project's map as data (migration 062): validate the list an agent writes."""

import json
import re
from typing import Any

from app.board import plan_map
from app.board.plan_map import MapError
from app.board.project_road import build

__all__ = ["build", "validate"]

MAX_PARTS = 40
MAX_LINKS = 60
MAX_LEVELS = 3
MAX_NOW = 4

_ID = re.compile(r"[a-z0-9-]{1,40}")
_ROAD = re.compile(r"[a-z0-9][a-z0-9-]{1,60}")
_PICTURE = re.compile(
    r"attachments/\d{4}-\d{2}/[A-Za-z0-9-]{8,64}-(10|[1-9])\.(webp|jpg|png)", re.ASCII
)
_PART_KEYS = ("id", "name", "what", "at", "in", "now", "picture", "quote")
_SIDES = ("left", "right", "below")


def _object(value: Any, what: str, keys: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise MapError(f"{what} must be an object")
    if unknown := [key for key in value if key not in keys]:
        raise MapError(f"{what} can't carry {unknown[0]!r}")
    return value


def _list(value: Any, what: str, limit: int) -> list[Any]:
    if not isinstance(value, list) or len(value) > limit:
        raise MapError(f"{what} must be a list of at most {limit}")
    return value


def _part(value: Any, place: int) -> str:
    """One part's own fields; how it sits among the others is checked once all ids are known."""
    pid = value.get("id") if isinstance(value, dict) else None
    if not isinstance(pid, str) or not _ID.fullmatch(pid):
        shown = f", not {pid!r}" if isinstance(pid, str) else ""
        raise MapError(f"part {place} in the list needs an id of 1 to 40 of a-z, 0-9 and -{shown}")
    named = f"part {pid!r}"
    part = _object(value, named, _PART_KEYS)
    plan_map._text(part.get("name"), f"{named} name", 40, required=True)
    plan_map._text(part.get("what"), f"{named} what", 80, required=True)
    if "at" in part:
        if part["at"] not in _SIDES:
            raise MapError(f"{named}: at is one of {', '.join(_SIDES)}, or left out")
        if "in" in part:
            raise MapError(f"{named} is in another part, so it has no at")
    for line in _list(part.get("now", []), f"{named} now", MAX_NOW):
        plan_map._text(line, f"{named} now line", 120)
    if "picture" in part:
        picture = _object(part["picture"], f"{named} picture", ("src", "caption"))
        src = picture.get("src")
        if not isinstance(src, str) or not _PICTURE.fullmatch(src):
            raise MapError(f"{named}: picture src must be a vault attachment path")
        plan_map._text(picture.get("caption", ""), f"{named} caption", 120)
    if "quote" in part:
        quote = _object(part["quote"], f"{named} quote", ("text", "from"))
        plan_map._text(quote.get("text"), f"{named} quote text", 400, required=True)
        plan_map._text(quote.get("from", ""), f"{named} quote from", 80)
    return pid


def _chains(parts: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Each part's id to itself and everything that holds it, nearest first."""
    holder = {p["id"]: p.get("in") for p in parts}
    for part in parts:
        if "in" not in part:
            continue
        if not isinstance(part["in"], str):
            raise MapError(f"part {part['id']!r}: in must be another part's id")
        if part["in"] not in holder:
            raise MapError(f"part {part['id']!r} is in {part['in']!r}, which does not exist")
    chains: dict[str, list[str]] = {}
    for pid in holder:
        chain = [pid]
        while (up := holder[chain[-1]]) is not None:
            if up in chain:
                raise MapError(f"part {up!r} is inside itself")
            chain.append(up)
        if len(chain) > MAX_LEVELS:
            raise MapError(f"part {pid!r} is more than {MAX_LEVELS} levels deep")
        chains[pid] = chain
    return chains


def _links(links: list[Any], chains: dict[str, list[str]]) -> None:
    seen: set[str] = set()
    for link in links:
        ends = link.split(" > ") if isinstance(link, str) else []
        if len(ends) != 2:
            shown = repr(link) if isinstance(link, str) else "something else"
            raise MapError(f"a link is 'a > b', not {shown}")
        for end in ends:
            if end not in chains:
                raise MapError(f"link {link!r}: there is no part {end!r}")
        start, stop = ends
        if start in chains[stop] or stop in chains[start]:
            raise MapError(f"link {link!r} joins a part to itself or to what holds it")
        if link in seen:
            raise MapError(f"link {link!r} is there twice")
        seen.add(link)


def validate(m: Any) -> None:
    """Raise MapError (422) unless `m` is a project's map: its shape, ids, links and limits."""
    m = _object(m, "a map", ("road", "parts", "links"))
    if "road" in m and not (isinstance(m["road"], str) and _ROAD.fullmatch(m["road"])):
        raise MapError("road must be a plan's slug, or left out")
    parts = _list(m.get("parts"), "parts", MAX_PARTS)
    if not parts:
        raise MapError("a map needs at least one part")
    seen: set[str] = set()
    for place, part in enumerate(parts, start=1):
        pid = _part(part, place)
        if pid in seen:
            raise MapError(f"two parts share the id {pid!r}")
        seen.add(pid)
    _links(_list(m.get("links"), "links", MAX_LINKS), _chains(parts))
    if len(json.dumps(m).encode()) > plan_map.MAX_BYTES:
        raise MapError(f"a map is at most {plan_map.MAX_BYTES // 1024} KiB; this one is bigger")
