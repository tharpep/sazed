"""The data a project's page is drawn from: its road, past and cards, read from the board."""

from collections import Counter
from datetime import datetime, timedelta
from typing import Any

from app.board import plan_map
from app.board.store import OFF_BOARD

MAX_STOP_STEPS = 14
STALLED_AFTER = timedelta(days=7)

_OPEN_STATUSES = tuple(s for s in plan_map.STATUSES if s not in ("done", "dropped"))


def _common_part(ids: list[str], carried: dict[str, str]) -> list[str]:
    """The part most of these cards carry, the first card winning a tie."""
    found = Counter(carried[i] for i in ids if i in carried)
    return [found.most_common(1)[0][0]] if found else []


def _step(sid: str, title: str, status: str, cards: list[str], **fields: Any) -> dict[str, Any]:
    return {
        "id": sid,
        "n": 0,
        "title": title,
        "sub": "",
        "note": "",
        "status": status,
        "needs": None,
        "later": False,
        "waits_for": [],
        "parts": [],
        "cards": cards,
        "done": 0,
        "total": 0,
    } | fields


def _workstream_steps(
    workstreams: list[dict[str, Any]], by_id: dict[str, Any], carried: dict[str, str]
) -> list[dict[str, Any]]:
    open_ones = [w for w in workstreams if w["state"] == "open"]
    open_ids = {w["id"] for w in open_ones}
    steps = []
    for ws in open_ones:
        cards = [c["id"] for c in ws["cards"] if c["id"] in by_id]
        steps.append(
            _step(
                ws["id"],
                ws["title"],
                ws["status"],
                cards,
                note=ws["summary"],
                waits_for=[d for d in ws["depends_on"] if d in open_ids],
                parts=_common_part(cards, carried),
                done=ws["progress"]["done"],
                total=ws["progress"]["total"],
            )
        )
    return steps


def _is_open(stop: dict[str, Any]) -> bool:
    return stop["resolved"]["status"] in _OPEN_STATUSES


def _road_order(m: dict[str, Any]) -> list[dict[str, Any]]:
    """The open stops by depth, then lane order."""
    lanes = {lane["id"]: i for i, lane in enumerate(m["lanes"])}
    stops = [s for s in m["stops"] if _is_open(s)]
    before: dict[str, list[str]] = {s["id"]: [] for s in stops}
    last: dict[str, str] = {}
    for stop in stops:
        if stop["lane"] in last:
            before[stop["id"]].append(last[stop["lane"]])
        last[stop["lane"]] = stop["id"]
    for edge in m["edges"]:
        if edge["from"] in before and edge["to"] in before:
            before[edge["to"]].append(edge["from"])
    depth: dict[str, int] = {}

    def walk(sid: str) -> int:
        if sid not in depth:
            depth[sid] = 0
            depth[sid] = 1 + max((walk(p) for p in before[sid]), default=0)
        return depth[sid]

    return sorted(stops, key=lambda s: (walk(s["id"]), lanes[s["lane"]]))


def _stop_cards(stop: dict[str, Any], by_id: dict[str, Any]) -> list[str]:
    return [c["id"] for c in stop["resolved"]["cards"] if c["id"] in by_id]


def _stop_parts(
    stop: dict[str, Any], by_id: dict[str, Any], parts: set[str], carried: dict[str, str]
) -> list[str]:
    if stop.get("part") in parts:
        return [stop["part"]]
    return _common_part(_stop_cards(stop, by_id), carried)


def _lane_cards(stops: list[dict[str, Any]], by_id: dict[str, Any]) -> list[str]:
    return list(dict.fromkeys(c for s in stops for c in _stop_cards(s, by_id)))


def road_cards(m: dict[str, Any], by_id: dict[str, Any]) -> list[str]:
    """The cards of a resolved plan map's open stops, in road order."""
    return _lane_cards(_road_order(m), by_id)


def _by_lane(m: dict[str, Any]) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    return [(lane, [s for s in m["stops"] if s["lane"] == lane["id"]]) for lane in m["lanes"]]


def drawn_cards(m: dict[str, Any], by_id: dict[str, Any]) -> list[str]:
    """The cards of what the page draws of a resolved plan map: its open stops, or its lanes."""
    if len(_road_order(m)) <= MAX_STOP_STEPS:
        return road_cards(m, by_id)
    drawn = [
        stops
        for _, stops in _by_lane(m)
        if any(_is_open(s) or s["resolved"]["status"] == "done" for s in stops)
    ]
    return _lane_cards([s for stops in drawn for s in stops], by_id)


def _stop_steps(
    m: dict[str, Any],
    ordered: list[dict[str, Any]],
    by_id: dict[str, Any],
    parts: set[str],
    carried: dict[str, str],
) -> list[dict[str, Any]]:
    open_ids = {s["id"] for s in ordered}
    steps = []
    for stop in ordered:
        waits = [
            e["from"]
            for e in m["edges"]
            if e["to"] == stop["id"] and e["from"] != stop["id"] and e["from"] in open_ids
        ]
        needs = stop.get("needs") or None
        progress = stop["resolved"]["progress"]
        parked = sum(c["stage"] == "parked" for c in stop["resolved"]["cards"])
        steps.append(
            _step(
                stop["id"],
                stop["title"],
                stop["resolved"]["status"],
                _stop_cards(stop, by_id),
                sub=stop.get("sub", ""),
                note=stop.get("note", ""),
                needs=needs,
                later=bool(needs and waits),
                waits_for=waits,
                parts=_stop_parts(stop, by_id, parts, carried),
                done=progress["done"],
                total=progress["total"] - parked,
            )
        )
    return steps


def _lane_steps(
    m: dict[str, Any], by_id: dict[str, Any], parts: set[str], carried: dict[str, str]
) -> list[dict[str, Any]]:
    steps = []
    for lane, stops in _by_lane(m):
        waiting = [s for s in stops if _is_open(s)]
        if not waiting:
            continue
        statuses = [s["resolved"]["status"] for s in stops]
        steps.append(
            _step(
                lane["id"],
                lane["name"],
                min((s["resolved"]["status"] for s in waiting), key=_OPEN_STATUSES.index),
                _lane_cards(stops, by_id),
                sub=lane.get("sub", ""),
                needs=next((s["needs"] for s in waiting if s.get("needs")), None),
                parts=list(
                    dict.fromkeys(p for s in waiting for p in _stop_parts(s, by_id, parts, carried))
                ),
                done=statuses.count("done"),
                total=len(statuses) - statuses.count("dropped"),
            )
        )
    return steps


def _past(
    workstreams: list[dict[str, Any]],
    done_lanes: list[tuple[dict[str, Any], list[str]]],
    by_id: dict[str, Any],
) -> list[dict[str, Any]]:
    """Done workstreams holding a done card and the done lanes, oldest first, undated first."""
    entries = []
    for ws in workstreams:
        cards = [c["id"] for c in ws["cards"] if c["id"] in by_id]
        if ws["state"] == "done" and any(by_id[c]["stage"] == "done" for c in cards):
            entries.append((ws["id"], ws["title"], cards))
    entries += [(lane["id"], lane["name"], cards) for lane, cards in done_lanes]
    dated = []
    for sid, title, cards in entries:
        newest = max((by_id[c]["done_at"] for c in cards if by_id[c]["done_at"]), default=None)
        date = newest.date().isoformat() if newest else None
        dated.append((newest, {"id": sid, "title": title, "date": date, "cards": cards}))
    dated.sort(key=lambda e: (e[0] is not None, e[0].timestamp() if e[0] else 0))
    return [entry for _, entry in dated]


def _card_status(card: dict[str, Any], now: datetime) -> str:
    if card["stage"] in ("done", "needs_me"):
        return card["stage"]
    if card["stage"] != "doing":
        return "next"
    moved = card["moved_at"]
    return "stalled" if moved and now - moved > STALLED_AFTER else "in_flight"


def _part_ids(the_map: dict[str, Any] | None) -> set[str]:
    return {p["id"] for p in the_map["parts"]} if the_map else set()


def _carried(
    parts: set[str], workstreams: list[dict[str, Any]], by_id: dict[str, Any]
) -> dict[str, str]:
    """The part each of the project's own cards names."""
    own = {c["id"] for ws in workstreams for c in ws["cards"]}
    return {i: c["part"] for i, c in by_id.items() if i in own and c.get("part") in parts}


def _from_stops(m: dict[str, Any], by_id: dict[str, Any], parts: set[str]) -> dict[str, str]:
    """The part of the first stop naming one that each card is on, open stops first."""
    found: dict[str, str] = {}
    for stop in [*_road_order(m), *(s for s in m["stops"] if not _is_open(s))]:
        if stop.get("part") in parts:
            for card_id in _stop_cards(stop, by_id):
                found.setdefault(card_id, stop["part"])
    return found


def _on_board(cards: list[dict[str, Any]]) -> dict[str, Any]:
    return {c["id"]: c for c in cards if c["stage"] not in OFF_BOARD}


def card_parts(
    the_map: dict[str, Any] | None,
    plan_map_: dict[str, Any] | None,
    workstreams: list[dict[str, Any]],
    cards: list[dict[str, Any]],
) -> dict[str, str]:
    """Each card's part by id: its own, else the one its stop on the road names."""
    parts, by_id = _part_ids(the_map), _on_board(cards)
    from_stops = _from_stops(plan_map_, by_id, parts) if plan_map_ else {}
    return from_stops | _carried(parts, workstreams, by_id)


def asking(
    the_map: dict[str, Any] | None,
    plan_map_: dict[str, Any],
    workstreams: list[dict[str, Any]],
    cards: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """The road's open stops that need something of Pryce with nothing open before them."""
    parts, by_id = _part_ids(the_map), _on_board(cards)
    carried = _carried(parts, workstreams, by_id)
    steps = _stop_steps(plan_map_, _road_order(plan_map_), by_id, parts, carried)
    return [s for s in steps if s["needs"] and not s["later"]]


def build(
    project: dict[str, Any],
    cards: list[dict[str, Any]],
    workstreams: list[dict[str, Any]],
    plan: dict[str, Any] | None,
    now: datetime,
) -> dict[str, Any]:
    """The body of GET /board/projects/{slug}/map; `plan` is the road's resolved plan map."""
    the_map = project["map"]
    parts = _part_ids(the_map)
    by_id = _on_board(cards)
    own = {c["id"] for ws in workstreams for c in ws["cards"]}
    carried = _carried(parts, workstreams, by_id)
    done_lanes: list[tuple[dict[str, Any], list[str]]] = []
    placed = card_parts(the_map, plan["map"] if plan else None, workstreams, cards)
    if plan is None:
        steps = _workstream_steps(workstreams, by_id, carried)
    else:
        m = plan["map"]
        ordered = _road_order(m)
        if len(ordered) <= MAX_STOP_STEPS:
            steps = _stop_steps(m, ordered, by_id, parts, carried)
        else:
            steps = _lane_steps(m, by_id, parts, carried)
            done_lanes = [
                (lane, _lane_cards(stops, by_id))
                for lane, stops in _by_lane(m)
                if any(s["resolved"]["status"] == "done" for s in stops)
                and not any(_is_open(s) for s in stops)
            ]
    on_step: dict[str, str] = {}
    for n, step in enumerate(steps, start=1):
        step["n"] = n
        for card_id in step["cards"]:
            on_step.setdefault(card_id, step["id"])
    past = _past(workstreams, done_lanes, by_id)
    wanted = own.union(drawn_cards(plan["map"], by_id) if plan else [])
    listed, problems = [], []
    road = the_map.get("road") if the_map else None
    if road and (plan is None or plan["slug"] != road):
        problems.append(f'road names plan "{road}", which does not exist or has no map')
    if the_map and plan:
        problems += [
            f'stop "{s["id"]}" names part "{s["part"]}", which the map does not have'
            for s in plan["map"]["stops"]
            if s.get("part") and s["part"] not in parts
        ]
    for card in cards:
        card_id = card["id"]
        if card_id not in wanted or card_id not in by_id:
            continue
        part = card["part"]
        if the_map and part and part not in parts and card_id in own:
            short = card_id.partition(":")[2][:8]
            problems.append(f'card {short} names part "{part}", which the map does not have')
        listed.append(
            {
                "id": card_id,
                "title": card["title"],
                "short": card.get("short"),
                "stage": card["stage"],
                "status": _card_status(card, now),
                "done_at": card["done_at"],
                "part": placed.get(card_id),
                "step": on_step.get(card_id),
            }
        )
    return {
        "slug": project["slug"],
        "title": project["title"],
        "summary": project["summary"],
        "version": project["map_version"],
        "saved_at": project["map_saved_at"],
        "map": the_map,
        "road": {"plan": plan["slug"] if plan else None, "steps": steps},
        "past": past,
        "cards": listed,
        "problems": problems,
    }
