"""A plan's map as data (plan 31 v3): validate, apply ops, resolve stop status from cards."""

import copy
import json
import re
import uuid
from collections.abc import Iterator
from typing import Any

from app.board import names

MAX_LANES = 8
MAX_STOPS = 80
MAX_EDGES = 120
MAX_BYTES = 64 * 1024
MAX_DEPTH = 16
TEXT_LIMITS = {"title": 60, "sub": 80, "note": 300, "needs": 60}
STATUSES = ("done", "needs_me", "in_flight", "blocked", "next", "planned", "dropped")
DROPPED = ("dismissed", "stale")

_ID = re.compile(r"[a-z0-9-]{1,40}")
_HEADING_ID = re.compile(r"[a-z0-9-]{1,64}")
_PARTS = ("lanes", "stops", "edges")
_RESERVED = {"resolved", "problems"}
_REWRITE = "rewrite:"
_UNSTORABLE = re.compile(r"[\x00\ud800-\udfff]")


class MapError(ValueError):
    """A map that can't be saved or read, with the HTTP status the routes answer with."""

    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


def _fail(message: str) -> MapError:
    return MapError(message)


def _text(value: Any, what: str, limit: int, *, required: bool = False) -> None:
    if not isinstance(value, str) or (required and not value):
        raise _fail(f"{what} must be {'a non-empty ' if required else ''}text")
    if len(value) > limit:
        raise _fail(f"{what} is over {limit} characters")
    _storable(value, what)


def _storable(value: str, what: str) -> None:
    """Refuse what Postgres text cannot hold: NUL and lone surrogates."""
    if _UNSTORABLE.search(value):
        raise _fail(f"{what} can't hold a NUL or a lone surrogate")


def _id(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise _fail(f"{what} id {value!r} must be 1 to 40 of a-z, 0-9 and -")
    return value


def _item(value: Any, kind: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _fail(f"a {kind} must be an object")
    if kind == "stop" and _RESERVED & set(value):
        raise _fail(f"a stop can't carry {sorted(_RESERVED & set(value))[0]!r}; the board sets it")
    return value


def _link(link: Any, stop: str) -> None:
    kind, _, ref = link.partition(":") if isinstance(link, str) else ("", "", "")
    if kind == "section" and _HEADING_ID.fullmatch(ref):
        return
    if kind == "item":
        try:
            if str(uuid.UUID(ref)) == ref:
                return
        except ValueError:
            pass
    raise _fail(f"stop {stop!r}: a link is item:<uuid> or section:<id>, not {link!r}")


def _lanes(lanes: list[Any]) -> set[str]:
    ids: set[str] = set()
    for lane in lanes:
        lane = _item(lane, "lane")
        ids.add(_id(lane.get("id"), "lane"))
        _text(lane.get("name"), "a lane name", 60, required=True)
        _text(lane.get("sub", ""), "a lane sub", 80)
    if len(ids) != len(lanes):
        raise _fail("two lanes share an id")
    return ids


def _stop(stop: Any, lane_ids: set[str]) -> str:
    stop = _item(stop, "stop")
    sid = _id(stop.get("id"), "stop")
    lane = stop.get("lane")
    if not isinstance(lane, str) or lane not in lane_ids:
        raise _fail(f"stop {sid!r} is in lane {lane!r}, which does not exist")
    _text(stop.get("title"), f"stop {sid!r} title", TEXT_LIMITS["title"], required=True)
    for field in ("sub", "note", "needs"):
        _text(stop.get(field, ""), f"stop {sid!r} {field}", TEXT_LIMITS[field])
    if "part" in stop:
        _id(stop["part"], f"stop {sid!r} part")
    links = stop.get("links", [])
    if not isinstance(links, list):
        raise _fail(f"stop {sid!r}: links must be a list")
    for link in links:
        _link(link, sid)
    if "status" in stop:
        if stop["status"] not in STATUSES:
            raise _fail(f"stop {sid!r}: status must be one of {', '.join(STATUSES)}")
        if any(link.startswith("item:") for link in links):
            raise _fail(f"stop {sid!r} links a card, so its status comes from the board")
    return sid


def validate(m: Any) -> None:
    """Raise MapError (422) unless `m` is a map: its shape, ids, links and limits."""
    if not isinstance(m, dict) or any(key not in m for key in _PARTS):
        raise _fail("a map is an object with lanes, stops and edges")
    if _too_deep(m):
        raise _fail(f"a map nests more than {MAX_DEPTH} levels deep")
    if _RESERVED & set(m):
        raise _fail(f"a map can't carry {sorted(_RESERVED & set(m))[0]!r}; the board sets it")
    if not all(isinstance(m[key], list) for key in _PARTS):
        raise _fail("lanes, stops and edges must each be a list")
    for key, limit in (("lanes", MAX_LANES), ("stops", MAX_STOPS), ("edges", MAX_EDGES)):
        if len(m[key]) > limit:
            raise _fail(f"a map holds at most {limit} {key}")
    lane_ids = _lanes(m["lanes"])
    stop_ids = [_stop(s, lane_ids) for s in m["stops"]]
    if len(set(stop_ids)) != len(stop_ids) or lane_ids & set(stop_ids):
        raise _fail("a stop id repeats, or is also a lane id")
    pairs = set()
    for edge in m["edges"]:
        edge = _item(edge, "edge")
        for end in ("from", "to"):
            if edge.get(end) not in stop_ids:
                raise _fail(f"no stop {edge.get(end)!r} for an edge to join")
        _text(edge.get("label", ""), "an edge label", 60)
        pairs.add((edge["from"], edge["to"]))
    if len(pairs) != len(m["edges"]):
        raise _fail("two edges join the same stops")
    for text in _strings(m):
        _storable(text, "a map")
    try:
        size = len(json.dumps(m, allow_nan=False).encode())
    except ValueError:
        raise _fail("a map can't hold NaN or Infinity") from None
    if size > MAX_BYTES:
        raise _fail(f"a map is at most {MAX_BYTES // 1024} KiB; this one is bigger")


def _too_deep(value: Any) -> bool:
    """Whether lists and objects nest past MAX_DEPTH, checked without recursion."""
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, dict | list):
            if depth > MAX_DEPTH:
                return True
            children = item.values() if isinstance(item, dict) else item
            stack.extend((child, depth + 1) for child in children)
    return False


def _strings(value: Any) -> Iterator[str]:
    """Every string in lists and objects, keys included; `_too_deep` must have passed."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict | list):
        children = [*value, *value.values()] if isinstance(value, dict) else value
        for child in children:
            yield from _strings(child)


def _merge(target: dict[str, Any], fields: Any, kind: str) -> None:
    """Fields onto target; a null clears one."""
    for key, value in _item(fields, kind).items():
        if value is None:
            target.pop(key, None)
        else:
            target[key] = value


def _index(items: list[dict[str, Any]], key: str, value: Any) -> int | None:
    return next((i for i, item in enumerate(items) if item.get(key) == value), None)


def _anchor(items: list[dict[str, Any]], after: Any, kind: str) -> int:
    at = _index(items, "id", after)
    if at is None:
        raise _fail(f"no {kind} {after!r} to place it after")
    return at


def _put(m: dict[str, Any], op: dict[str, Any], kind: str, key: str) -> None:
    """put_lane and put_stop: merge into the item with that id or add it, placed by `after`."""
    fields = op.get(kind)
    if not isinstance(fields, dict) or not isinstance(fields.get("id"), str):
        raise _fail(f"put_{kind} needs a {kind} with an id")
    items = m[key]
    at = _index(items, "id", fields["id"])
    after = op.get("after")
    if at is None:
        item: dict[str, Any] = {}
        _merge(item, fields, kind)
        items.insert(len(items) if after is None else _anchor(items, after, kind) + 1, item)
        return
    _merge(items[at], fields, kind)
    if after is not None:
        if after == fields["id"]:
            raise _fail(f"{after!r} can't go after itself")
        item = items.pop(at)
        items.insert(_anchor(items, after, kind) + 1, item)


def _put_edge(m: dict[str, Any], op: dict[str, Any]) -> None:
    fields = op.get("edge")
    if not isinstance(fields, dict):
        raise _fail("put_edge needs an edge")
    stops = {s["id"] for s in m["stops"]}
    for end in ("from", "to"):
        if not isinstance(fields.get(end), str) or fields[end] not in stops:
            raise _fail(f"no stop {fields.get(end)!r} for an edge to join")
    for edge in m["edges"]:
        if (edge["from"], edge["to"]) == (fields["from"], fields["to"]):
            _merge(edge, fields, "edge")
            return
    edge = {}
    _merge(edge, fields, "edge")
    m["edges"].append(edge)


def _shape(m: Any) -> dict[str, Any]:
    """`m` as a dict of lanes, stops and edges that the ops can walk, or a 422."""
    if not isinstance(m, dict) or not all(isinstance(m.get(key), list) for key in _PARTS):
        raise _fail("this map is malformed; replace it with put_map")
    for key in ("lanes", "stops"):
        if not all(isinstance(i, dict) and isinstance(i.get("id"), str) for i in m[key]):
            raise _fail(f"every {key[:-1]} needs an id; replace the map with put_map")
    for edge in m["edges"]:
        if not isinstance(edge, dict) or not all(
            isinstance(edge.get(e), str) for e in ("from", "to")
        ):
            raise _fail("every edge needs a from and a to; replace the map with put_map")
    return m


def _remove(m: dict[str, Any], op: dict[str, Any]) -> None:
    target = op.get("id")
    if _index(m["stops"], "id", target) is not None:
        m["stops"] = [s for s in m["stops"] if s["id"] != target]
        m["edges"] = [e for e in m["edges"] if target not in (e["from"], e["to"])]
    elif isinstance(target, str) and "->" in target:
        ends = tuple(target.split("->", 1))
        kept = [e for e in m["edges"] if (e["from"], e["to"]) != ends]
        if len(kept) == len(m["edges"]):
            raise _fail(f"no edge {target!r}")
        m["edges"] = kept
    elif _index(m["lanes"], "id", target) is not None:
        if _index(m["stops"], "lane", target) is not None:
            raise _fail(f"lane {target!r} still has stops; remove or move them first")
        m["lanes"] = [lane for lane in m["lanes"] if lane["id"] != target]
    else:
        raise _fail(f"no stop, lane or edge {target!r} to remove")


def _stop_ids(m: dict[str, Any]) -> set[str]:
    stops = m.get("stops")
    return (
        {s["id"] for s in stops if isinstance(s, dict) and "id" in s}
        if isinstance(stops, list)
        else set()
    )


def apply(current: dict[str, Any] | None, ops: list[dict[str, Any]], reason: str) -> dict[str, Any]:
    """The map after `ops` applied in order, all or nothing; MapError for a bad or empty result."""
    if not isinstance(ops, list) or not ops:
        raise _fail("send at least one op")
    if _too_deep(ops):
        raise _fail(f"ops nest more than {MAX_DEPTH} levels deep")
    work = copy.deepcopy(current)
    for op in ops:
        kind = op.get("op") if isinstance(op, dict) else None
        if kind == "put_map":
            work = copy.deepcopy(op.get("map"))
            continue
        if work is None:
            raise _fail("this plan has no map yet; start with put_map")
        work = _shape(work)
        if kind == "put_lane":
            _put(work, op, "lane", "lanes")
        elif kind == "put_stop":
            _put(work, op, "stop", "stops")
        elif kind == "put_edge":
            _put_edge(work, op)
        elif kind == "remove":
            _remove(work, op)
        else:
            raise _fail(f"unknown op {kind!r}")
    validate(work)
    assert work is not None
    if work == current:
        raise _fail("nothing changed")
    if current:
        before = _stop_ids(current)
        lost = before - _stop_ids(work)
        if len(lost) * 2 > len(before) and not reason.lower().startswith(_REWRITE):
            raise _fail(
                f"this removes {len(lost)} of {len(before)} stops; "
                f"start the reason with {_REWRITE!r} if that's intended"
            )
    return work


def _read(stop: dict[str, Any], cards: list[dict[str, Any]], clean: bool) -> dict[str, Any]:
    """One stop's status from the cards behind its links."""
    hand = stop.get("status")
    zero = {"done": 0, "total": 0}
    shown = [
        {"id": c["id"], "title": c["title"], "stage": c["stage"]} | names.ref_short(c)
        for c in cards
    ]
    if not stop.get("links"):
        return {"status": hand or "planned", "progress": zero, "by_hand": True, "cards": []}
    if not cards:
        out: dict[str, Any] = {
            "status": hand or "planned",
            "progress": zero,
            "by_hand": bool(hand),
            "cards": [],
        }
        if clean:
            out["note"] = "no cards yet"
        return out
    live = [c["stage"] for c in cards if c["stage"] not in DROPPED]
    progress = {"done": live.count("done"), "total": len(live)}
    if not live:
        status = "dropped"
    elif progress["done"] == len(live):
        status = "done"
    elif "needs_me" in live:
        status = "needs_me"
    elif "doing" in live:
        status = "in_flight"
    elif "next" in live:
        status = "next"
    else:
        status = "planned"
    return {"status": status, "progress": progress, "by_hand": False, "cards": shown}


def resolve(
    m: dict[str, Any], cards: list[dict[str, Any]], sections: list[str], plan_id: str
) -> dict[str, Any]:
    """The map with `resolved` on each stop and `problems` for links that reach nothing."""
    by_id = {c["id"]: c for c in cards}
    by_section: dict[str, list[dict[str, Any]]] = {}
    for c in cards:
        if c.get("plan_id") == plan_id and c.get("plan_section"):
            by_section.setdefault(c["plan_section"], []).append(c)
    out = copy.deepcopy(m)
    problems: list[dict[str, str]] = []
    for stop in out["stops"]:
        found: dict[str, dict[str, Any]] = {}
        broken = 0
        for link in stop.get("links", []):
            kind, _, ref = link.partition(":")
            if kind == "item" and link in by_id:
                found.setdefault(link, by_id[link])
            elif kind == "section" and ref in sections:
                for c in by_section.get(ref, []):
                    found.setdefault(c["id"], c)
            else:
                problems.append({"stop": stop["id"], "link": link})
                broken += 1
        read = _read(stop, list(found.values()), clean=not broken)
        if stop.get("needs") and read["status"] not in ("done", "dropped"):
            read["status"] = "needs_me"
        stop["resolved"] = read
    out["problems"] = problems
    return out
