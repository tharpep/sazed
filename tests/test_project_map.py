"""A project's map: app/board/project_map.py, the pure half, and migration 062.

Interface under test: `validate(map)` raises plan_map.MapError (`.status` 422) naming the bad part
or link, and returns None; `build(project, cards, workstreams, plan, now)` returns the body of
GET /board/projects/{slug}/map. `project` is the projects row with `map` already decoded, `cards`
are the board's card views for every project, `workstreams` the project's rollup rows with their
cards, and `plan` is None or {"slug", "map"} with the map resolved by plan_map.resolve.
"""

import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.encoders import jsonable_encoder

from app.board import plan_map, rollup, service
from app.board.plan_map import MapError

MIGRATIONS = Path(__file__).parent.parent / "app" / "migrations"
NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
SAVED = datetime(2026, 12, 28, 9, 30, tzinfo=UTC)
PLAN_ID = str(uuid.UUID(int=77))


def test_migration_062_adds_the_map_columns_and_the_cards_part_idempotently():
    [path] = MIGRATIONS.glob("062_*.sql")
    assert path.name == "062_project_maps.sql"
    sql = re.sub(r"--[^\n]*", "", path.read_text(encoding="utf-8"))
    text = " ".join(sql.split())
    assert text.count("ADD COLUMN") == text.count("ADD COLUMN IF NOT EXISTS") == 4
    for column in (
        "map JSONB",
        "map_version INT NOT NULL DEFAULT 0",
        "map_saved_at TIMESTAMPTZ",
        "part TEXT",
    ):
        assert f"ADD COLUMN IF NOT EXISTS {column}" in text
    altered = set(re.findall(r"ALTER TABLE (\w+)", text))
    assert altered == {"projects", "backlog_items"}


def validate(m):
    from app.board import project_map

    return project_map.validate(m)


def the_map(**over) -> dict:
    return {
        "road": "trail-map-next",
        "parts": [
            {"id": "you", "name": "You", "what": "Who you are on a walk", "at": "left"},
            {"id": "world", "name": "A trail", "what": "Everything on it"},
            {
                "id": "place",
                "name": "Places",
                "what": "Where things are",
                "in": "world",
                "now": ["Places show who is there"],
                "picture": {
                    "src": "attachments/2026-12/abcdefgh-1.webp",
                    "caption": "A test trail",
                },
                "quote": {"text": "The gate is shut.", "from": "A test trail"},
            },
            {"id": "base", "name": "Underneath", "what": "Saves and checks", "at": "below"},
        ],
        "links": ["you > world"],
    } | over


def part(m: dict, pid: str) -> dict:
    return next(p for p in m["parts"] if p["id"] == pid)


def plain(pid: str, **fields) -> dict:
    return {"id": pid, "name": "A part", "what": "Something on it"} | fields


def refused(m) -> str:
    with pytest.raises(MapError) as caught:
        validate(m)
    assert caught.value.status == 422
    return str(caught.value)


def test_the_example_map_is_valid():
    assert validate(the_map()) is None


def _set(pid, **fields):
    return lambda m: part(m, pid).update(fields)


def _drop(pid, key):
    return lambda m: part(m, pid).pop(key)


def _add(*parts):
    return lambda m: m["parts"].extend(parts)


def _links(*links):
    return lambda m: m.update(links=list(links))


def _picture(**fields):
    return lambda m: part(m, "place")["picture"].update(fields)


def _quote(**fields):
    return lambda m: part(m, "place")["quote"].update(fields)


def _many_links(n):
    def change(m):
        ids = [f"p{i}" for i in range(12)]
        m["parts"] = [plain(i) for i in ids]
        m["links"] = [f"{a} > {b}" for a in ids for b in ids if a != b][:n]

    return change


ACCEPTED = {
    "one part": lambda m: m.update(parts=[plain("only")], links=[]),
    "40 parts": _add(*[plain(f"p{i}") for i in range(36)]),
    "40 character id": _add(plain("x" * 40)),
    "40 character name": _set("world", name="x" * 40),
    "80 character what": _set("world", what="x" * 80),
    "at right": _set("world", at="right"),
    "three levels": _add(plain("gate", **{"in": "place"})),
    "4 lines now": _set("place", now=["x" * 120] * 4),
    "no lines now": _set("place", now=[]),
    "jpg picture": _picture(src="attachments/2026-12/abcdefgh-10.jpg"),
    "png picture, 64 character name": _picture(src=f"attachments/2026-12/{'a' * 64}-2.png"),
    "120 character caption": _picture(caption="x" * 120),
    "no caption": lambda m: part(m, "place")["picture"].pop("caption"),
    "400 character quote": _quote(text="x" * 400),
    "80 character quote source": _quote(**{"from": "x" * 80}),
    "quote with no source": lambda m: part(m, "place")["quote"].pop("from"),
    "no road": lambda m: m.pop("road"),
    "no links": _links(),
    "60 links": _many_links(60),
    "links both ways": _links("you > world", "world > you"),
    "link between siblings": lambda m: (
        m["parts"].append(plain("path", **{"in": "world"})),
        m.update(links=["place > path"]),
    ),
    "link from outside to inside": _links("you > place"),
}


@pytest.mark.parametrize("change", ACCEPTED.values(), ids=ACCEPTED.keys())
def test_a_map_inside_every_limit_is_accepted(change):
    m = the_map()
    change(m)
    assert validate(m) is None


REFUSED = {
    "parts not a list": (lambda m: m.update(parts={}), ""),
    "no parts key": (lambda m: m.pop("parts"), ""),
    "no parts": (lambda m: m.update(parts=[], links=[]), ""),
    "41 parts": (_add(*[plain(f"p{i}") for i in range(37)]), ""),
    "a part that is text": (_add("lodge"), ""),
    "upper case id": (_add(plain("Lodge")), "Lodge|5"),
    "41 character id": (_add(plain("x" * 41)), "x" * 41 + "|5"),
    "empty id": (_add(plain("")), ""),
    "id that is a number": (_add(plain(7)), ""),
    "no id": (_add({"name": "A part", "what": "Something"}), ""),
    "repeated id": (_add(plain("place")), "place"),
    "no name": (_drop("place", "name"), "place"),
    "empty name": (_set("place", name=""), "place"),
    "41 character name": (_set("place", name="x" * 41), "place"),
    "name that is a number": (_set("place", name=7), "place"),
    "no what": (_drop("place", "what"), "place"),
    "empty what": (_set("place", what=""), "place"),
    "81 character what": (_set("place", what="x" * 81), "place"),
    "unknown at": (_set("world", at="top"), "world"),
    "at that is a list": (_set("world", at=[]), "world"),
    "at on a part that is in another": (_set("place", at="left"), "place"),
    "in an unknown part": (_set("place", **{"in": "ghost"}), "place"),
    "in that is a list": (_set("place", **{"in": []}), "place"),
    "in itself": (_set("place", **{"in": "place"}), "place"),
    "a cycle of two": (_set("world", **{"in": "place"}), "place|world"),
    "a fourth level": (
        _add(plain("gate", **{"in": "place"}), plain("latch", **{"in": "gate"})),
        "latch",
    ),
    "5 lines now": (_set("place", now=["a"] * 5), "place"),
    "121 character line": (_set("place", now=["x" * 121]), "place"),
    "now that is text": (_set("place", now="walking"), "place"),
    "a line that is a number": (_set("place", now=[7]), "place"),
    "picture that is text": (_set("place", picture="a.webp"), "place"),
    "picture with no src": (lambda m: part(m, "place")["picture"].pop("src"), "place"),
    "picture at a web address": (_picture(src="https://example.com/a.webp"), "place"),
    "picture outside attachments": (_picture(src="notes/2026-12/abcdefgh-1.webp"), "place"),
    "picture with a leading slash": (_picture(src="/attachments/2026-12/abcdefgh-1.webp"), "place"),
    "picture name too short": (_picture(src="attachments/2026-12/abcdefg-1.webp"), "place"),
    "picture name too long": (_picture(src=f"attachments/2026-12/{'a' * 65}-1.webp"), "place"),
    "picture number 11": (_picture(src="attachments/2026-12/abcdefgh-11.webp"), "place"),
    "picture number 0": (_picture(src="attachments/2026-12/abcdefgh-0.webp"), "place"),
    "picture that is a gif": (_picture(src="attachments/2026-12/abcdefgh-1.gif"), "place"),
    "picture src with a newline": (
        _picture(src="attachments/2026-12/abcdefgh-1.webp\n"),
        "place",
    ),
    "121 character caption": (_picture(caption="x" * 121), "place"),
    "unknown key in a picture": (_picture(alt="a trail"), "place"),
    "quote that is text": (_set("place", quote="shut"), "place"),
    "quote with no text": (lambda m: part(m, "place")["quote"].pop("text"), "place"),
    "401 character quote": (_quote(text="x" * 401), "place"),
    "81 character quote source": (_quote(**{"from": "x" * 81}), "place"),
    "unknown key in a quote": (_quote(who="a walker"), "place"),
    "unknown key in a part": (_set("place", colour="teal"), "place"),
    "unknown key in the map": (lambda m: m.update(theme="dark"), ""),
    "road that is a number": (lambda m: m.update(road=7), ""),
    "road that is no slug": (lambda m: m.update(road="The Next Walks"), ""),
    "links not a list": (lambda m: m.update(links="you > world"), ""),
    "61 links": (_many_links(61), ""),
    "a link that is a list": (_links(["you", "world"]), ""),
    "a link with no spaces": (_links("you>world"), "you>world"),
    "a link with two arrows": (_links("you > world > base"), "you > world > base"),
    "a link from an unknown part": (_links("ghost > world"), "ghost"),
    "a link to an unknown part": (_links("you > ghost"), "ghost"),
    "a link to itself": (_links("you > you"), "you > you"),
    "a link into its own inside": (_links("world > place"), "world > place"),
    "a link out to what holds it": (_links("place > world"), "place > world"),
    "a link two levels down": (
        lambda m: (
            m["parts"].append(plain("gate", **{"in": "place"})),
            m.update(links=["world > gate"]),
        ),
        "world > gate",
    ),
    "a repeated link": (_links("you > world", "you > world"), "you > world"),
}


@pytest.mark.parametrize(("change", "named"), REFUSED.values(), ids=REFUSED.keys())
def test_a_map_past_a_limit_is_refused_and_the_message_names_what_is_wrong(change, named):
    m = the_map()
    change(m)
    message = refused(m)
    assert any(word in message for word in named.split("|")), message


@pytest.mark.parametrize("bad", [None, "a map", 7, []], ids=repr)
def test_something_that_is_not_a_map_is_refused(bad):
    refused(bad)


def test_a_map_is_at_most_64_kib_though_it_breaks_no_other_limit():
    def full(letter: str) -> dict:
        return {
            "parts": [
                plain(
                    f"p{i}",
                    now=[letter * 120] * 4,
                    quote={"text": letter * 400, "from": letter * 80},
                )
                for i in range(40)
            ],
            "links": [],
        }

    assert validate(full("x")) is None
    refused(full("山"))


CANT_HOLD = "can't hold a NUL or a lone surrogate"

PART_TEXTS = {
    "name": (lambda m, t: part(m, "you").update(name=t), "you"),
    "what": (lambda m, t: part(m, "you").update(what=t), "you"),
    "a now line": (lambda m, t: part(m, "place").update(now=["Fine", t]), "place"),
    "picture caption": (lambda m, t: part(m, "place")["picture"].update(caption=t), "place"),
    "quote text": (lambda m, t: part(m, "place")["quote"].update(text=t), "place"),
    "quote source": (lambda m, t: part(m, "place")["quote"].update({"from": t}), "place"),
}


@pytest.mark.parametrize(
    "bad", ["\x00", "\ud800", "\udfff"], ids=["a NUL", "a high surrogate", "a low surrogate"]
)
@pytest.mark.parametrize(("put", "pid"), PART_TEXTS.values(), ids=PART_TEXTS.keys())
def test_part_text_postgres_cannot_hold_is_refused_and_the_part_is_named(put, pid, bad):
    m = the_map()
    put(m, f"a{bad}b")
    message = refused(m)
    assert message.endswith(CANT_HOLD), message
    assert f"'{pid}'" in message, message


def test_the_refusal_of_unstorable_text_names_the_place_it_is_in():
    m = the_map()
    part(m, "you")["name"] = "Yo\x00u"
    assert refused(m) == f"part 'you' name {CANT_HOLD}"


@pytest.mark.parametrize(("put", "pid"), PART_TEXTS.values(), ids=PART_TEXTS.keys())
def test_other_unusual_text_is_still_accepted_in_a_part(put, pid):
    m = the_map()
    put(m, "a\n\t\U0001f332 é b")
    assert validate(m) is None


MAP = {key: value for key, value in the_map().items() if key != "road"}


def cid(n: int) -> str:
    return f"item:{uuid.UUID(int=n)}"


def wid(n: int) -> str:
    return str(uuid.UUID(int=1000 + n))


def day(month: int, number: int) -> datetime:
    return datetime(2026, month, number, 12, 0, tzinfo=UTC)


def card(n: int, stage: str = "next", ws: int | None = None, **extra) -> dict:
    return {
        "id": cid(n),
        "title": f"Card {n}",
        "stage": stage,
        "done_at": day(11, 18) if stage == "done" else None,
        "moved_at": None,
        "workstream_id": wid(ws) if ws else None,
        "plan_id": None,
        "plan_section": None,
        "part": None,
    } | extra


def ws(n: int, state: str = "open", after: tuple[int, ...] = (), title: str | None = None) -> dict:
    return {
        "id": uuid.UUID(int=1000 + n),
        "title": title or f"Walk {n}",
        "summary": "",
        "position": n,
        "state": state,
        "depends_on": [uuid.UUID(int=1000 + a) for a in after],
    }


def stop(sid: str, lane: str = "main", *cards: int, **fields) -> dict:
    out = {"id": sid, "lane": lane, "title": f"Stop {sid}"} | fields
    if cards:
        out["links"] = [cid(n) for n in cards]
    return out


def road_plan(stops: list[dict], lanes=("main",), edges=(), cards=()) -> dict:
    m = {
        "lanes": [{"id": lane, "name": lane.title()} for lane in lanes],
        "stops": stops,
        "edges": [{"from": a, "to": b} for a, b in edges],
    }
    return {"slug": "trail-map-next", "map": plan_map.resolve(m, list(cards), [], PLAN_ID)}


def filler(n: int, lane: str = "huts") -> list[dict]:
    """Enough open stops in one lane to make the road show lanes."""
    return [stop(f"{lane}-{i}", lane) for i in range(n)]


def build(*, map=MAP, cards=(), streams=(), plan=None) -> dict:
    from app.board import project_map

    project = {
        "id": uuid.UUID(int=500),
        "slug": "trail-map",
        "title": "Trail map",
        "summary": "A map of walks",
        "plan": None,
        "map": map,
        "map_version": 3 if map else 0,
        "map_saved_at": SAVED if map else None,
    }
    by_ws: dict[str, list[dict]] = {}
    for c in cards:
        if c["workstream_id"]:
            by_ws.setdefault(c["workstream_id"], []).append(c)
    rows = rollup.workstreams(list(streams), by_ws)
    return jsonable_encoder(project_map.build(project, list(cards), rows, plan, NOW))


def steps(out: dict) -> dict[str, dict]:
    return {s["id"]: s for s in out["road"]["steps"]}


def step_ids(out: dict) -> list[str]:
    return [s["id"] for s in out["road"]["steps"]]


def listed(out: dict) -> dict[str, dict]:
    found = {c["id"]: c for c in out["cards"]}
    assert len(found) == len(out["cards"]), "a card is listed twice"
    return found


STEP_KEYS = {
    "id",
    "n",
    "title",
    "sub",
    "note",
    "status",
    "needs",
    "later",
    "waits_for",
    "parts",
    "cards",
    "done",
    "total",
}


def test_the_body_carries_the_project_and_its_map():
    out = build()
    assert set(out) == {
        "slug",
        "title",
        "summary",
        "version",
        "saved_at",
        "map",
        "road",
        "past",
        "cards",
        "problems",
    }
    assert (out["slug"], out["title"], out["summary"]) == (
        "trail-map",
        "Trail map",
        "A map of walks",
    )
    assert (out["version"], out["saved_at"]) == (3, jsonable_encoder(SAVED))
    assert out["map"] == MAP
    assert out["road"] == {"plan": None, "steps": []}
    assert (out["past"], out["cards"], out["problems"]) == ([], [], [])


def test_a_project_without_a_map_has_a_null_map_and_the_rest_still_comes():
    cards = [card(1, ws=1, part="place"), card(2, "done", ws=2)]
    out = build(map=None, cards=cards, streams=[ws(1), ws(2, "done")])
    assert (out["map"], out["version"], out["saved_at"]) == (None, 0, None)
    assert step_ids(out) == [wid(1)]
    assert [p["id"] for p in out["past"]] == [wid(2)]
    assert set(listed(out)) == {cid(1), cid(2)}
    assert listed(out)[cid(1)]["part"] is None


def test_without_a_plan_the_steps_are_the_open_workstreams_in_order():
    cards = [card(1, "doing", ws=1, moved_at=NOW), card(2, "done", ws=1), card(3, ws=2)]
    streams = [ws(3, "done"), ws(2, after=(1,)), ws(1), ws(4, "dropped")]
    out = build(cards=cards, streams=streams)
    assert out["road"]["plan"] is None
    assert step_ids(out) == [wid(1), wid(2)]
    first, second = out["road"]["steps"]
    assert set(first) == set(second) == STEP_KEYS
    assert (first["n"], second["n"]) == (1, 2)
    assert (first["title"], second["title"]) == ("Walk 1", "Walk 2")
    assert (first["status"], second["status"]) == ("in_flight", "blocked")
    assert (first["done"], first["total"]) == (1, 2)
    assert (second["done"], second["total"]) == (0, 1)
    assert sorted(first["cards"]) == [cid(1), cid(2)]
    assert second["cards"] == [cid(3)]
    for step in (first, second):
        assert (step["needs"], step["later"], step["parts"]) == (None, False, [])


def test_a_workstream_step_waits_only_for_the_open_workstreams_it_depends_on():
    streams = [ws(1), ws(2, "done"), ws(3, "dropped"), ws(4, after=(1, 2, 3))]
    out = build(streams=streams)
    assert steps(out)[wid(4)]["waits_for"] == [wid(1)]
    assert steps(out)[wid(1)]["waits_for"] == []


def test_a_workstream_step_takes_the_part_most_of_its_cards_carry():
    cards = [card(1, ws=1, part="you"), card(2, ws=1, part="place"), card(3, ws=1, part="place")]
    assert steps(build(cards=cards, streams=[ws(1)]))[wid(1)]["parts"] == ["place"]


def test_the_open_stops_of_a_plan_map_are_the_steps():
    cards = [card(1, "done"), card(2, "doing", moved_at=NOW)]
    stops = [
        stop("survey", status="done"),
        stop("gate", "main", 1, 2, sub="The north one", note="Needs oil"),
        stop("fence", status="dropped"),
        stop("signs", status="next"),
    ]
    out = build(cards=cards, streams=[ws(1)], plan=road_plan(stops, cards=cards))
    assert out["road"]["plan"] == "trail-map-next"
    assert step_ids(out) == ["gate", "signs"]
    gate, signs = out["road"]["steps"]
    assert set(gate) == set(signs) == STEP_KEYS
    assert (gate["n"], signs["n"]) == (1, 2)
    assert (gate["title"], gate["sub"], gate["note"]) == (
        "Stop gate",
        "The north one",
        "Needs oil",
    )
    assert (gate["status"], signs["status"]) == ("in_flight", "next")
    assert (gate["done"], gate["total"], gate["cards"]) == (1, 2, [cid(1), cid(2)])
    assert (signs["done"], signs["total"], signs["cards"]) == (0, 0, [])
    assert (gate["needs"], gate["later"], gate["waits_for"], gate["parts"]) == (None, False, [], [])


TWO_LANES = [("b1", "b"), ("a1", "a"), ("a2", "a"), ("b2", "b"), ("a3", "a")]

ORDER = {
    "lanes side by side, in lane order": ("ab", TWO_LANES, [], (), "a1 b1 a2 b2 a3"),
    "lane order breaks a tie": ("ba", TWO_LANES, [], (), "b1 a1 b2 a2 a3"),
    "an edge pushes a stop later": ("ab", TWO_LANES, [("a2", "b1")], (), "a1 a2 a3 b1 b2"),
    "the deepest of the stops before counts": (
        "ba",
        TWO_LANES,
        [("a1", "b1"), ("a3", "b1")],
        (),
        "a1 a2 a3 b1 b2",
    ),
    "an edge from a finished stop adds no depth": (
        "ab",
        TWO_LANES,
        [("a1", "b1")],
        ("a1",),
        "a2 b1 a3 b2",
    ),
    "a finished stop in a lane adds no depth": (
        "ba",
        [*TWO_LANES, ("b3", "b")],
        [],
        ("a2",),
        "b1 a1 b2 a3 b3",
    ),
}


@pytest.mark.parametrize(
    ("lanes", "stops", "edges", "finished", "expected"), ORDER.values(), ids=ORDER.keys()
)
def test_stops_are_ordered_by_depth_and_then_by_lane(lanes, stops, edges, finished, expected):
    made = [stop(s, lane, **({"status": "done"} if s in finished else {})) for s, lane in stops]
    out = build(plan=road_plan(made, lanes=tuple(lanes), edges=edges))
    assert step_ids(out) == expected.split()
    assert [s["n"] for s in out["road"]["steps"]] == list(range(1, len(expected.split()) + 1))


CYCLES = {
    "two stops into each other": [("a1", "b1"), ("b1", "a1")],
    "a stop into itself": [("a1", "a1")],
    "an edge against its own lane": [("a2", "a1")],
    "a loop across two lanes": [("a2", "b1"), ("b2", "a1")],
}


@pytest.mark.parametrize("edges", CYCLES.values(), ids=CYCLES.keys())
def test_a_cycle_of_edges_neither_hangs_nor_fails_the_read(edges):
    made = [stop(s, s[0]) for s in ("a1", "a2", "b1", "b2")]
    out = build(plan=road_plan(made, lanes=("a", "b"), edges=edges))
    assert sorted(step_ids(out)) == ["a1", "a2", "b1", "b2"]
    assert [s["n"] for s in out["road"]["steps"]] == [1, 2, 3, 4]


def test_a_stop_waits_for_the_open_stops_with_an_edge_into_it():
    made = [
        stop("a1", "a"),
        stop("a2", "a"),
        stop("b1", "b"),
        stop("old", "b", status="done"),
        stop("gone", "b", status="dropped"),
    ]
    edges = [("b1", "a2"), ("old", "a2"), ("gone", "a2")]
    out = build(plan=road_plan(made, lanes=("a", "b"), edges=edges))
    assert {sid: s["waits_for"] for sid, s in steps(out).items()} == {
        "a1": [],
        "a2": ["b1"],
        "b1": [],
    }


def test_needs_shows_on_an_open_stop_and_is_later_while_it_waits():
    made = [
        stop("paint", needs="pick a colour"),
        stop("hang", needs="a yes"),
        stop("sweep", status="next"),
        stop("old", status="done", needs="nothing now"),
    ]
    out = build(plan=road_plan(made, edges=[("paint", "hang"), ("paint", "sweep")]))
    got = {sid: (s["needs"], s["later"], s["status"]) for sid, s in steps(out).items()}
    assert got == {
        "paint": ("pick a colour", False, "needs_me"),
        "hang": ("a yes", True, "needs_me"),
        "sweep": (None, False, "next"),
    }


@pytest.mark.parametrize(
    ("open_stops", "lanes_shown"),
    [(14, False), (15, True)],
    ids=["14 open stops stay stops", "15 open stops become lanes"],
)
def test_more_than_14_open_stops_are_shown_as_lanes(open_stops, lanes_shown):
    made = filler(open_stops) + [stop(f"old-{i}", "huts", status="done") for i in range(3)]
    made += [stop(f"gone-{i}", "huts", status="dropped") for i in range(2)]
    out = build(plan=road_plan(made, lanes=("huts",)))
    if lanes_shown:
        assert step_ids(out) == ["huts"]
    else:
        assert step_ids(out) == [f"huts-{i}" for i in range(14)]


def test_a_lane_with_an_open_stop_is_one_step_holding_all_its_stops_cards():
    cards = [card(1, "done"), card(2, "doing", moved_at=NOW)]
    made = [
        stop("clear", "paths", 1),
        stop("widen", "paths", 2),
        stop("pave", "paths", status="dropped"),
        *filler(14),
        stop("first", "old", status="done"),
        stop("never", "gone", status="dropped"),
    ]
    lanes = ("paths", "huts", "old", "gone")
    edges = [("huts-0", "widen")]
    out = build(cards=cards, plan=road_plan(made, lanes=lanes, edges=edges, cards=cards))
    assert step_ids(out) == ["paths", "huts"]
    paths, huts = out["road"]["steps"]
    assert set(paths) == STEP_KEYS
    assert (paths["n"], huts["n"]) == (1, 2)
    assert (paths["title"], huts["title"]) == ("Paths", "Huts")
    assert (paths["done"], paths["total"]) == (1, 2)
    assert (huts["done"], huts["total"]) == (0, 14)
    assert paths["cards"] == [cid(1), cid(2)]
    assert (paths["waits_for"], huts["waits_for"]) == ([], [])
    assert (paths["needs"], paths["later"]) == (None, False)


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        (["planned", "planned"], "planned"),
        (["done", "planned"], "planned"),
        (["planned", "next"], "next"),
        (["next", "blocked"], "blocked"),
        (["blocked", "in_flight"], "in_flight"),
        (["in_flight", "needs_me"], "needs_me"),
        (["needs_me", "planned", "next"], "needs_me"),
    ],
    ids=lambda v: "+".join(v) if isinstance(v, list) else v,
)
def test_a_lane_takes_the_most_urgent_status_among_its_stops(statuses, expected):
    made = [stop(f"s{i}", "paths", status=s) for i, s in enumerate(statuses)] + filler(14)
    out = build(plan=road_plan(made, lanes=("paths", "huts")))
    assert steps(out)["paths"]["status"] == expected


def test_a_lane_takes_the_first_needs_among_its_open_stops():
    made = [
        stop("old", "paths", status="done", needs="already given"),
        stop("plain", "paths"),
        stop("first", "paths", needs="pick a route"),
        stop("second", "paths", needs="pick a day"),
        *filler(14),
    ]
    out = build(plan=road_plan(made, lanes=("paths", "huts")))
    assert (steps(out)["paths"]["needs"], steps(out)["paths"]["later"]) == ("pick a route", False)
    assert steps(out)["huts"]["needs"] is None


PARTS = {
    "the stop's own part wins over its cards": ("base", ["place", "place"], ["base"]),
    "the part most cards carry": (None, ["you", "place", "place"], ["place"]),
    "the first card wins a tie": (None, ["place", "you"], ["place"]),
    "the first card wins a tie, other way round": (None, ["you", "place"], ["you"]),
    "cards with no part": (None, [None, None], []),
    "cards with no part don't outvote one": (None, [None, None, "you"], ["you"]),
    "a part the map lost doesn't count": (None, ["gone", "gone", "you"], ["you"]),
    "no cards and no part": (None, [], []),
}


@pytest.mark.parametrize(("own", "carried", "expected"), PARTS.values(), ids=PARTS.keys())
def test_a_steps_parts_come_from_the_stop_or_else_its_cards(own, carried, expected):
    cards = [card(i + 1, ws=1, part=p) for i, p in enumerate(carried)]
    fields = {"part": own} if own else {}
    made = [stop("gate", "main", *range(1, len(cards) + 1), **fields)]
    out = build(cards=cards, streams=[ws(1)], plan=road_plan(made, cards=cards))
    assert steps(out)["gate"]["parts"] == expected


def test_a_lane_has_every_part_of_its_open_stops_once_each_in_order():
    cards = [card(1, ws=1, part="you")]
    made = [
        stop("clear", "paths", status="done", part="base"),
        stop("widen", "paths", 1),
        stop("pave", "paths", part="place"),
        stop("sign", "paths", part="you"),
        stop("sweep", "paths"),
        *filler(14),
    ]
    plan = road_plan(made, lanes=("paths", "huts"), cards=cards)
    out = build(cards=cards, streams=[ws(1)], plan=plan)
    assert steps(out)["paths"]["parts"] == ["you", "place"]
    assert steps(out)["huts"]["parts"] == []


def test_past_is_the_done_workstreams_with_a_done_card_oldest_first():
    cards = [
        card(1, "done", ws=1, done_at=day(11, 2)),
        card(2, "done", ws=1, done_at=day(11, 18)),
        card(3, "done", ws=2, done_at=day(11, 10)),
        card(4, ws=3),
        card(5, "done", ws=5),
        card(6, "done", ws=6),
    ]
    streams = [
        ws(1, "done", title="A first walk"),
        ws(2, "done"),
        ws(3, "done", title="Nothing done in it"),
        ws(4, "done", title="No cards"),
        ws(5, "dropped"),
        ws(6),
    ]
    out = build(cards=cards, streams=streams)
    assert [p["id"] for p in out["past"]] == [wid(2), wid(1)]
    second, first = out["past"]
    assert set(first) == {"id", "title", "date", "cards"}
    assert (first["title"], first["date"]) == ("A first walk", "2026-11-18")
    assert second["date"] == "2026-11-10"
    assert sorted(first["cards"]) == [cid(1), cid(2)]


def test_done_lanes_join_the_past_when_the_steps_are_lanes_undated_first():
    cards = [
        card(1, "done", done_at=day(11, 20)),
        card(2, "done", ws=1, done_at=day(11, 18)),
        card(3, "done", done_at=day(12, 1)),
    ]
    made = [
        stop("late", "bridge", 1),
        stop("by-hand", "survey", status="done"),
        stop("half", "huts", 3),
        stop("never", "gone", status="dropped"),
        *filler(15),
    ]
    lanes = ("bridge", "survey", "huts", "gone")
    plan = road_plan(made, lanes=lanes, cards=cards)
    out = build(cards=cards, streams=[ws(1, "done")], plan=plan)
    assert step_ids(out) == ["huts"]
    assert [(p["id"], p["date"]) for p in out["past"]] == [
        ("survey", None),
        (wid(1), "2026-11-18"),
        ("bridge", "2026-11-20"),
    ]
    assert [p["title"] for p in out["past"]][::2] == ["Survey", "Bridge"]
    assert [p["cards"] for p in out["past"]] == [[], [cid(2)], [cid(1)]]
    assert {cid(1), cid(2), cid(3)} == set(listed(out))


def test_a_done_lane_is_not_past_while_the_steps_are_stops():
    cards = [card(1, "done")]
    made = [stop("late", "bridge", 1), stop("open", "huts")]
    out = build(cards=cards, plan=road_plan(made, lanes=("bridge", "huts"), cards=cards))
    assert step_ids(out) == ["open"]
    assert out["past"] == []


def test_the_cards_are_the_projects_own_and_the_linked_ones_once_each_without_dismissed():
    own = card(1, ws=1)
    own_past = card(2, "done", ws=2)
    elsewhere = card(3, ws=9)
    unrelated = card(4, ws=9)
    dismissed = card(5, "dismissed")
    made = [stop("gate", "main", 1, 3, 5), stop("signs", "main", 3)]
    plan = road_plan(made, cards=[own, own_past, elsewhere, unrelated, dismissed])
    on_board = [own, own_past, elsewhere, unrelated]
    out = build(cards=on_board, streams=[ws(1), ws(2, "done")], plan=plan)
    assert set(listed(out)) == {cid(1), cid(2), cid(3)}
    assert steps(out)["gate"]["cards"] == [cid(1), cid(3)]
    assert (steps(out)["gate"]["done"], steps(out)["gate"]["total"]) == (0, 2)


def test_a_listed_card_carries_its_title_stage_date_and_step():
    cards = [card(1, ws=1), card(2, "done", ws=2, done_at=day(11, 18))]
    out = build(cards=cards, streams=[ws(1), ws(2, "done")])
    found = listed(out)
    keys = {"id", "title", "short", "stage", "status", "done_at", "part", "step"}
    assert set(found[cid(1)]) == keys
    assert found[cid(1)] == {
        "id": cid(1),
        "title": "Card 1",
        "short": None,
        "stage": "next",
        "status": "next",
        "done_at": None,
        "part": None,
        "step": wid(1),
    }
    assert found[cid(2)]["done_at"] == jsonable_encoder(day(11, 18))
    assert (found[cid(2)]["status"], found[cid(2)]["step"]) == ("done", None)


def test_a_card_on_a_lane_step_names_the_lane():
    cards = [card(1)]
    made = [stop("clear", "paths", 1), *filler(14)]
    out = build(cards=cards, plan=road_plan(made, lanes=("paths", "huts"), cards=cards))
    assert listed(out)[cid(1)]["step"] == "paths"


WEEK = timedelta(days=7)


@pytest.mark.parametrize(
    ("stage", "moved_ago", "status"),
    [
        ("done", WEEK * 3, "done"),
        ("needs_me", WEEK * 3, "needs_me"),
        ("next", WEEK * 3, "next"),
        ("inbox", None, "next"),
        ("doing", timedelta(days=1), "in_flight"),
        ("doing", WEEK, "in_flight"),
        ("doing", WEEK + timedelta(minutes=1), "stalled"),
        ("doing", WEEK * 3, "stalled"),
        ("doing", None, "in_flight"),
    ],
    ids=str,
)
def test_a_cards_status_follows_its_stage_and_a_quiet_week_stalls_it(stage, moved_ago, status):
    moved = NOW - moved_ago if moved_ago else None
    out = build(cards=[card(1, stage, ws=1, moved_at=moved)], streams=[ws(1)])
    assert (listed(out)[cid(1)]["stage"], listed(out)[cid(1)]["status"]) == (stage, status)


@pytest.mark.parametrize(
    ("own", "stop_part", "expected"),
    [
        ("you", "base", "you"),
        (None, "base", "base"),
        ("gone", "base", "base"),
        ("you", None, "you"),
        (None, None, None),
        ("gone", None, None),
    ],
    ids=str,
)
def test_a_cards_part_is_its_own_when_the_map_has_it_else_its_stops(own, stop_part, expected):
    cards = [card(1, ws=1, part=own)]
    fields = {"part": stop_part} if stop_part else {}
    plan = road_plan([stop("gate", "main", 1, **fields)], cards=cards)
    out = build(cards=cards, streams=[ws(1)], plan=plan)
    assert listed(out)[cid(1)]["part"] == expected


def test_a_card_naming_a_part_the_map_does_not_have_is_a_problem():
    lost = card(1, ws=1, id="item:1234abcd-0000-4000-8000-000000000001", part="gone")
    kept = card(2, ws=1, part="place")
    out = build(cards=[lost, kept], streams=[ws(1)])
    assert out["problems"] == ['card 1234abcd names part "gone", which the map does not have']


def test_a_parked_card_is_neither_listed_nor_counted_on_its_step():
    parked, live, shut = card(1, "parked"), card(2, "doing", ws=1), card(3, "done", ws=1)
    made = [
        stop("lone", "main", 1),
        stop("pair", "main", 1, 2),
        stop("shut", "main", 1, 3),
    ]
    plan = road_plan(made, cards=[parked, live, shut])
    out = build(cards=[live, shut], streams=[ws(1)], plan=plan)
    got = {sid: (s["cards"], s["done"], s["total"]) for sid, s in steps(out).items()}
    assert got == {
        "lone": ([], 0, 0),
        "pair": ([cid(2)], 0, 1),
        "shut": ([cid(3)], 1, 1),
    }
    assert set(listed(out)) == {cid(2), cid(3)}


@pytest.mark.parametrize(
    ("own", "stop_part", "parts"),
    [("you", None, ["you"]), (None, None, []), (None, "base", ["base"])],
    ids=["outnumbered by another project's", "only another project's has one", "the stop has one"],
)
def test_another_projects_card_never_uses_its_own_part_here(own, stop_part, parts):
    mine = card(1, ws=1, part=own)
    theirs = [card(2, ws=9, part="place"), card(3, ws=9, part="place")]
    fields = {"part": stop_part} if stop_part else {}
    plan = road_plan([stop("gate", "main", 2, 3, 1, **fields)], cards=[mine, *theirs])
    out = build(cards=[mine, *theirs], streams=[ws(1)], plan=plan)
    assert steps(out)["gate"]["parts"] == parts
    assert [listed(out)[c["id"]]["part"] for c in theirs] == [stop_part, stop_part]
    assert listed(out)[cid(1)]["part"] == (own or stop_part)


def test_a_stops_part_that_the_map_lacks_is_a_problem_naming_the_stop_and_the_part():
    out = build(plan=road_plan([stop("lookout", part="tower"), stop("gate", part="place")]))
    [problem] = out["problems"]
    assert "lookout" in problem and "tower" in problem


def test_a_job_card_beside_item_cards_is_left_off_without_failing_the_read():
    job = {
        "id": uuid.UUID(int=900),
        "status": "needs_input",
        "title": "A job",
        "requested_by": "console",
        "params": {},
        "meta": {},
        "created_at": NOW,
        "started_at": NOW,
        "finished_at": None,
    }
    beside = service._job_card(job, {}) | {"moved_at": None}
    out = build(cards=[beside, card(1, ws=1, part="place")], streams=[ws(1)])
    assert set(listed(out)) == {cid(1)}
    assert steps(out)[wid(1)]["cards"] == [cid(1)]
    assert steps(out)[wid(1)]["parts"] == ["place"]
    assert out["problems"] == []


def test_an_in_that_names_no_part_is_named_with_the_part_that_holds_it():
    m = the_map()
    part(m, "place")["in"] = "ghost"
    message = refused(m)
    assert "ghost" in message and "place" in message


@pytest.mark.parametrize(
    "bad",
    [{"name": "A part", "what": "Something"}, plain(""), plain(12), "lodge"],
    ids=["no id", "empty id", "a number for an id", "not an object"],
)
def test_a_part_with_no_usable_id_is_named_by_its_place_in_the_list(bad):
    m = the_map()
    m["parts"] += [plain("shed"), plain("well"), bad]
    message = refused(m)
    assert re.search(r"(?<!\d)7(?!\d)", message), message


def test_a_cycle_names_a_part_inside_it_and_not_one_that_hangs_off_it():
    m = the_map(links=[])
    m["parts"] = [
        plain("hanger", **{"in": "ring-a"}),
        plain("ring-a", **{"in": "ring-b"}),
        plain("ring-b", **{"in": "ring-a"}),
    ]
    message = refused(m)
    assert "ring-a" in message or "ring-b" in message, message
    assert "hanger" not in message
