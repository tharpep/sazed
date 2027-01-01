"""Plan maps as data (plan 31 v3, S2): app/board/plan_map.py, the pure half.

Interface under test: `validate(map)` raises MapError (`.status` 422) and returns None;
`apply(map | None, ops, reason) -> map` returns a new map and never touches its input;
`resolve(map, cards, sections, plan_id) -> map` adds `resolved` to each stop and `problems` to
the map. An op is `{"op": "put_map" | "put_lane" | "put_stop" | "put_edge" | "remove", ...}`.
A card is `{id, title, stage, plan_id, plan_section}`; an off-board item has its status as stage.
"""

import copy
import json
import uuid

import pytest

from app.board import plan_map, plan_text, plans
from app.board.plan_map import MapError

PLAN = "11111111-0000-0000-0000-000000000001"
OTHER_PLAN = "11111111-0000-0000-0000-000000000002"
CARD_A = uuid.UUID(int=1)


def base() -> dict:
    return {
        "lanes": [
            {"id": "here", "name": "This session", "sub": "board, delegation"},
            {"id": "side", "name": "Parallel lane", "sub": "different files"},
        ],
        "stops": [
            {
                "id": "triage",
                "lane": "here",
                "title": "Inbox triage",
                "sub": "23 to 0",
                "status": "done",
            },
            {
                "id": "cards-true",
                "lane": "here",
                "title": "1. Cards stay true",
                "links": [f"item:{CARD_A}", "section:step-1"],
            },
            {"id": "gemini", "lane": "side", "title": "Gemini probe", "status": "next"},
        ],
        "edges": [{"from": "triage", "to": "cards-true"}],
    }


def with_stop(**fields) -> dict:
    m = base()
    m["stops"].append({"id": "extra", "lane": "here", "title": "Extra"} | fields)
    return m


def stop_ids(m: dict) -> list[str]:
    return [s["id"] for s in m["stops"]]


def invalid(m: dict) -> MapError:
    with pytest.raises(MapError) as caught:
        plan_map.validate(m)
    assert caught.value.status == 422
    return caught.value


def test_the_example_map_is_valid():
    assert plan_map.validate(base()) is None


def test_a_map_error_carries_its_status_and_message():
    e = MapError("a stale base", 409)
    assert (e.status, str(e)) == (409, "a stale base")
    assert MapError("no stop 'x'").status == 422


@pytest.mark.parametrize("bad", ["", "Upper", "under_score", "has space", "dot.id", "x" * 41])
def test_an_id_outside_the_pattern_is_refused_on_lanes_and_stops(bad):
    m = base()
    m["stops"][0]["id"] = bad
    invalid(m)
    m = base()
    m["lanes"][1]["id"] = bad
    m["stops"][2]["lane"] = bad
    invalid(m)


@pytest.mark.parametrize("good", ["a", "x" * 40, "0-9", "step-1"])
def test_an_id_inside_the_pattern_is_accepted(good):
    m = base()
    m["stops"][2]["id"] = good
    assert plan_map.validate(m) is None


def test_a_duplicate_stop_id_is_refused():
    m = base()
    m["stops"][2]["id"] = "triage"
    invalid(m)


def test_a_stop_id_that_is_a_lane_id_is_refused_so_remove_can_tell_them_apart():
    m = base()
    m["stops"][2]["id"] = "here"
    invalid(m)


def test_a_duplicate_edge_is_refused():
    m = base()
    m["edges"].append({"from": "triage", "to": "cards-true"})
    invalid(m)


def test_a_stop_in_a_lane_that_does_not_exist_is_refused():
    m = base()
    m["stops"][0]["lane"] = "nowhere"
    invalid(m)


def test_an_edge_to_a_stop_that_does_not_exist_is_refused():
    m = base()
    m["edges"].append({"from": "triage", "to": "ghost"})
    invalid(m)


@pytest.mark.parametrize("missing", ["id", "lane", "title"])
def test_a_stop_needs_an_id_a_lane_and_a_title(missing):
    m = base()
    del m["stops"][0][missing]
    invalid(m)


@pytest.mark.parametrize(("field", "limit"), [("title", 60), ("sub", 80), ("note", 300)], ids=str)
def test_a_stop_text_may_reach_its_limit_and_no_further(field, limit):
    ok = base()
    ok["stops"][2][field] = "x" * limit
    assert plan_map.validate(ok) is None
    over = base()
    over["stops"][2][field] = "x" * (limit + 1)
    invalid(over)


def test_eight_lanes_are_allowed_and_a_ninth_is_not():
    m = {
        "lanes": [{"id": f"l{i}", "name": "L", "sub": ""} for i in range(8)],
        "stops": [],
        "edges": [],
    }
    assert plan_map.validate(m) is None
    m["lanes"].append({"id": "l8", "name": "L", "sub": ""})
    invalid(m)


def _wide(stops: int, edges: int = 0) -> dict:
    m = {"lanes": [{"id": "l", "name": "L", "sub": ""}], "stops": [], "edges": []}
    m["stops"] = [{"id": f"s{i}", "lane": "l", "title": f"S{i}"} for i in range(stops)]
    pairs = [(f"s{i}", f"s{j}") for i in range(stops) for j in range(i + 1, stops)]
    m["edges"] = [{"from": a, "to": b} for a, b in pairs[:edges]]
    return m


def test_eighty_stops_and_a_hundred_twenty_edges_are_allowed():
    assert plan_map.validate(_wide(80, 120)) is None


def test_an_eighty_first_stop_is_refused():
    invalid(_wide(81))


def test_a_hundred_twenty_first_edge_is_refused():
    invalid(_wide(80, 121))


def test_a_map_over_64_kib_is_refused_though_it_breaks_no_other_limit():
    m = _wide(80)
    for i, stop in enumerate(m["stops"]):
        stop["links"] = [f"item:{uuid.UUID(int=i * 100 + k)}" for k in range(40)]
    assert len(json.dumps(m).encode()) > 64 * 1024
    assert "64" in str(invalid(m)) or "size" in str(invalid(m)).lower()


@pytest.mark.parametrize(
    "link",
    [
        f"item:{CARD_A}",
        "section:step-1",
        "section:goal",
    ],
)
def test_the_two_link_forms_are_accepted(link):
    assert plan_map.validate(with_stop(links=[link])) is None


@pytest.mark.parametrize(
    "link",
    [
        "item:not-a-uuid",
        "item:",
        "section:",
        "section:Bad Id",
        "section:UPPER",
        f"job:{CARD_A}",
        "step:p31/one",
        "plan:p31",
        str(CARD_A),
        "https://example.com",
    ],
)
def test_any_other_link_form_is_refused(link):
    invalid(with_stop(links=[link]))


def test_a_status_on_a_stop_linked_to_a_card_is_refused():
    invalid(with_stop(links=[f"item:{CARD_A}"], status="done"))


def test_a_status_on_a_stop_linked_to_a_card_and_a_section_is_refused():
    invalid(with_stop(links=["section:step-1", f"item:{CARD_A}"], status="next"))


def test_a_status_on_a_stop_linked_only_to_sections_is_accepted():
    assert plan_map.validate(with_stop(links=["section:step-1"], status="next")) is None


@pytest.mark.parametrize(
    "status", ["done", "needs_me", "in_flight", "blocked", "next", "planned", "dropped"]
)
def test_every_step_status_is_a_valid_hand_status(status):
    assert plan_map.validate(with_stop(status=status)) is None


def test_a_status_outside_the_step_vocabulary_is_refused():
    invalid(with_stop(status="green"))


def apply(m, *ops, reason="edit the map"):
    return plan_map.apply(m, list(ops), reason)


def test_put_map_makes_the_first_map():
    out = apply(None, {"op": "put_map", "map": base()})
    assert out == base()


def test_put_map_replaces_a_map_and_refuses_an_invalid_one():
    new = {"lanes": [{"id": "only", "name": "Only", "sub": ""}], "stops": [], "edges": []}
    assert apply(base(), {"op": "put_map", "map": new}, reason="rewrite: new shape") == new
    broken = base()
    broken["stops"][0]["lane"] = "nowhere"
    with pytest.raises(MapError) as caught:
        apply(None, {"op": "put_map", "map": broken})
    assert caught.value.status == 422


def test_apply_returns_a_new_map_and_leaves_its_input_alone():
    m = base()
    out = apply(m, {"op": "put_stop", "stop": {"id": "new", "lane": "here", "title": "N"}})
    assert out is not m
    assert m == base()
    assert "new" in stop_ids(out)


def test_put_stop_adds_a_new_stop_at_the_end():
    out = apply(base(), {"op": "put_stop", "stop": {"id": "new", "lane": "side", "title": "N"}})
    assert stop_ids(out) == ["triage", "cards-true", "gemini", "new"]


def test_put_stop_after_places_a_new_stop():
    out = apply(
        base(),
        {"op": "put_stop", "stop": {"id": "new", "lane": "here", "title": "N"}, "after": "triage"},
    )
    assert stop_ids(out) == ["triage", "new", "cards-true", "gemini"]


def test_put_stop_merges_the_given_fields_into_an_existing_stop():
    out = apply(base(), {"op": "put_stop", "stop": {"id": "gemini", "title": "Gemini delegate"}})
    stop = out["stops"][2]
    assert stop == {"id": "gemini", "lane": "side", "title": "Gemini delegate", "status": "next"}


def test_put_stop_after_moves_an_existing_stop_and_keeps_the_rest_of_it():
    out = apply(base(), {"op": "put_stop", "stop": {"id": "gemini"}, "after": "triage"})
    assert stop_ids(out) == ["triage", "gemini", "cards-true"]
    assert out["stops"][1]["status"] == "next"


def test_put_stop_with_an_unknown_after_is_refused():
    with pytest.raises(MapError) as caught:
        apply(
            base(),
            {"op": "put_stop", "stop": {"id": "new", "lane": "here", "title": "N"}, "after": "x"},
        )
    assert caught.value.status == 422


def test_put_stop_null_clears_a_field_so_a_link_can_replace_a_hand_status():
    out = apply(
        base(),
        {"op": "put_stop", "stop": {"id": "triage", "status": None, "links": [f"item:{CARD_A}"]}},
    )
    assert "status" not in out["stops"][0]
    assert out["stops"][0]["links"] == [f"item:{CARD_A}"]


def test_put_stop_adding_a_card_link_to_a_stop_with_a_status_is_refused():
    with pytest.raises(MapError) as caught:
        apply(base(), {"op": "put_stop", "stop": {"id": "triage", "links": [f"item:{CARD_A}"]}})
    assert caught.value.status == 422


def test_put_stop_in_an_unknown_lane_is_refused():
    with pytest.raises(MapError) as caught:
        apply(base(), {"op": "put_stop", "stop": {"id": "new", "lane": "void", "title": "N"}})
    assert caught.value.status == 422


def test_put_stop_with_a_lane_id_is_refused_as_a_duplicate():
    with pytest.raises(MapError) as caught:
        apply(base(), {"op": "put_stop", "stop": {"id": "here", "lane": "here", "title": "N"}})
    assert caught.value.status == 422


def test_put_lane_merges_into_an_existing_lane():
    out = apply(base(), {"op": "put_lane", "lane": {"id": "side", "sub": "other files"}})
    assert out["lanes"][1] == {"id": "side", "name": "Parallel lane", "sub": "other files"}


def test_put_lane_adds_a_lane_and_after_places_it():
    out = apply(
        base(),
        {"op": "put_lane", "lane": {"id": "mid", "name": "Middle", "sub": ""}, "after": "here"},
    )
    assert [lane["id"] for lane in out["lanes"]] == ["here", "mid", "side"]


def test_put_edge_adds_an_edge_and_a_repeat_updates_its_label():
    out = apply(base(), {"op": "put_edge", "edge": {"from": "triage", "to": "gemini"}})
    assert out["edges"][-1] == {"from": "triage", "to": "gemini"}
    out = apply(
        out, {"op": "put_edge", "edge": {"from": "triage", "to": "gemini", "label": "then"}}
    )
    assert [e for e in out["edges"] if e["to"] == "gemini"] == [
        {"from": "triage", "to": "gemini", "label": "then"}
    ]


def test_put_edge_to_a_stop_that_does_not_exist_says_no_stop_and_is_422():
    with pytest.raises(MapError) as caught:
        apply(base(), {"op": "put_edge", "edge": {"from": "triage", "to": "ghost"}})
    assert caught.value.status == 422
    assert "no stop" in str(caught.value)


def test_an_edge_may_name_a_stop_added_earlier_in_the_same_patch():
    out = apply(
        base(),
        {"op": "put_stop", "stop": {"id": "new", "lane": "here", "title": "N"}},
        {"op": "put_edge", "edge": {"from": "gemini", "to": "new"}},
    )
    assert {"from": "gemini", "to": "new"} in out["edges"]


def test_remove_drops_a_stop_and_the_edges_that_touched_it():
    out = apply(base(), {"op": "remove", "id": "triage"})
    assert stop_ids(out) == ["cards-true", "gemini"]
    assert out["edges"] == []
    plan_map.validate(out)


def test_remove_drops_an_edge_by_from_arrow_to():
    out = apply(base(), {"op": "remove", "id": "triage->cards-true"})
    assert out["edges"] == []
    assert stop_ids(out) == ["triage", "cards-true", "gemini"]


def test_remove_drops_an_empty_lane_and_refuses_one_with_stops():
    m = base()
    m["lanes"].append({"id": "spare", "name": "Spare", "sub": ""})
    out = apply(m, {"op": "remove", "id": "spare"})
    assert [lane["id"] for lane in out["lanes"]] == ["here", "side"]
    with pytest.raises(MapError) as caught:
        apply(base(), {"op": "remove", "id": "side"})
    assert caught.value.status == 422


def test_remove_of_an_unknown_id_is_refused():
    with pytest.raises(MapError) as caught:
        apply(base(), {"op": "remove", "id": "ghost"})
    assert caught.value.status == 422


def test_an_unknown_op_and_an_empty_op_list_are_refused():
    with pytest.raises(MapError) as caught:
        apply(base(), {"op": "teleport"})
    assert caught.value.status == 422
    with pytest.raises(MapError) as caught:
        plan_map.apply(base(), [], "nothing to do")
    assert caught.value.status == 422


def test_ops_apply_all_or_nothing():
    m = base()
    with pytest.raises(MapError):
        apply(
            m,
            {"op": "put_stop", "stop": {"id": "new", "lane": "here", "title": "N"}},
            {"op": "remove", "id": "ghost"},
        )
    assert m == base()


def test_a_patch_that_changes_nothing_is_refused():
    with pytest.raises(MapError) as caught:
        apply(base(), {"op": "put_stop", "stop": {"id": "gemini", "title": "Gemini probe"}})
    assert caught.value.status == 422
    assert "nothing changed" in str(caught.value)


def test_a_patch_that_adds_and_then_removes_the_same_stop_is_a_no_op_and_refused():
    with pytest.raises(MapError) as caught:
        apply(
            base(),
            {"op": "put_stop", "stop": {"id": "new", "lane": "here", "title": "N"}},
            {"op": "remove", "id": "new"},
        )
    assert caught.value.status == 422


def test_a_result_that_breaks_a_limit_is_refused():
    m = _wide(80)
    with pytest.raises(MapError) as caught:
        apply(m, {"op": "put_stop", "stop": {"id": "s80", "lane": "l", "title": "One more"}})
    assert caught.value.status == 422


def ten() -> dict:
    return _wide(10)


def removals(n: int) -> list[dict]:
    return [{"op": "remove", "id": f"s{i}"} for i in range(n)]


def test_removing_six_of_ten_stops_without_rewrite_is_refused():
    with pytest.raises(MapError) as caught:
        plan_map.apply(ten(), removals(6), "tidy up")
    assert caught.value.status == 422
    assert "rewrite:" in str(caught.value)


def test_removing_six_of_ten_stops_with_a_rewrite_reason_is_allowed():
    out = plan_map.apply(ten(), removals(6), "rewrite: cut the dead branch")
    assert len(out["stops"]) == 4


def test_removing_exactly_half_is_not_over_half():
    out = plan_map.apply(ten(), removals(5), "tidy up")
    assert len(out["stops"]) == 5


def test_replacing_over_half_the_stops_with_put_map_needs_rewrite_too():
    new = _wide(10)
    for i, stop in enumerate(new["stops"]):
        stop["id"] = f"n{i}"
    new["edges"] = []
    with pytest.raises(MapError) as caught:
        plan_map.apply(ten(), [{"op": "put_map", "map": new}], "swap them")
    assert caught.value.status == 422
    assert (
        len(plan_map.apply(ten(), [{"op": "put_map", "map": new}], "rewrite: new map")["stops"])
        == 10
    )


def test_a_stops_card_carries_its_name():
    linked = f"item:{uuid.UUID(int=7)}"
    card = {
        "id": linked,
        "title": "Upload queue",
        "stage": "next",
        "short": "Photos are backed up",
        "plan_id": None,
        "plan_section": None,
    }

    out = plan_map.resolve(with_stop(links=[linked]), [card], [], str(uuid.UUID(int=2)))

    (shown,) = out["stops"][-1]["resolved"]["cards"]
    assert shown["short"] == "Photos are backed up"


async def test_a_card_that_left_the_board_is_named_only_for_the_title_it_has(monkeypatch):
    kept, renamed = uuid.UUID(int=7), uuid.UUID(int=8)
    m = with_stop(links=[f"item:{kept}", f"item:{renamed}"])

    def left(card_id, short_for):
        return {
            "id": card_id,
            "title": "Upload queue",
            "status": "dismissed",
            "plan_id": None,
            "plan_section": None,
            "short": "Photos are backed up",
            "short_for": short_for,
        }

    class Pool:
        async def fetchrow(self, sql, *args):
            if sql.startswith("SELECT body, map"):
                return {"body": "", "map": json.dumps(m)}
            return {"id": uuid.UUID(int=3), "current_version": 1}

        async def fetch(self, sql, *args):
            return [left(kept, "Upload queue"), left(renamed, "An older title")]

    monkeypatch.setattr(plans, "get_pool", Pool)

    out = await plans.get_map("invented-plan", cards=[])

    shown = out["map"]["stops"][-1]["resolved"]["cards"]
    assert {c["id"]: c.get("short") for c in shown} == {
        f"item:{kept}": "Photos are backed up",
        f"item:{renamed}": None,
    }


def card(n: int, stage: str, section: str | None = None, plan: str = PLAN, **extra) -> dict:
    return {
        "id": f"item:{uuid.UUID(int=n)}",
        "title": f"Card {n}",
        "stage": stage,
        "plan_id": plan,
        "plan_section": section,
    } | extra


def link(n: int) -> str:
    return f"item:{uuid.UUID(int=n)}"


def stop_with(links=None, status=None) -> dict:
    stop = {"id": "s", "lane": "l", "title": "S"}
    if links is not None:
        stop["links"] = links
    if status:
        stop["status"] = status
    return {"lanes": [{"id": "l", "name": "L", "sub": ""}], "stops": [stop], "edges": []}


def resolved(links=None, cards=(), sections=("step-1",), status=None) -> dict:
    out = plan_map.resolve(stop_with(links, status), list(cards), list(sections), PLAN)
    return out["stops"][0]["resolved"]


def stages(*names: str) -> tuple[list[str], list[dict]]:
    cards = [card(i + 1, name) for i, name in enumerate(names)]
    return [link(i + 1) for i in range(len(names))], cards


def several(*names: str) -> dict:
    links, cards = stages(*names)
    return resolved(links, cards)


def test_a_stop_with_no_link_takes_its_hand_status_and_says_so():
    r = resolved(None, status="blocked")
    assert (r["status"], r["by_hand"], r["cards"]) == ("blocked", True, [])


def test_a_stop_with_no_link_and_no_status_reads_planned_by_hand():
    r = resolved(None)
    assert (r["status"], r["by_hand"]) == ("planned", True)


@pytest.mark.parametrize(
    ("stage", "status"),
    [
        ("done", "done"),
        ("needs_me", "needs_me"),
        ("doing", "in_flight"),
        ("next", "next"),
        ("inbox", "planned"),
        ("parked", "planned"),
        ("dismissed", "dropped"),
        ("stale", "dropped"),
    ],
)
def test_one_card_reads_its_stage(stage, status):
    r = resolved([link(1)], [card(1, stage)])
    assert (r["status"], r["by_hand"]) == (status, False)


def test_one_card_counts_one_of_one_and_a_dropped_card_counts_nothing():
    assert resolved([link(1)], [card(1, "done")])["progress"] == {"done": 1, "total": 1}
    assert resolved([link(1)], [card(1, "doing")])["progress"] == {"done": 0, "total": 1}
    assert resolved([link(1)], [card(1, "dismissed")])["progress"] == {"done": 0, "total": 0}


def test_several_cards_all_done_reads_done():
    r = several("done", "done")
    assert (r["status"], r["progress"]) == ("done", {"done": 2, "total": 2})


def test_several_cards_any_needs_me_wins_over_doing_and_next():
    assert several("done", "doing", "needs_me", "next")["status"] == "needs_me"


def test_several_cards_with_one_doing_read_in_flight_with_k_of_n_done():
    r = several("done", "doing", "inbox")
    assert (r["status"], r["progress"]) == ("in_flight", {"done": 1, "total": 3})


def test_several_cards_with_a_next_and_none_doing_read_next():
    assert several("done", "next", "inbox")["status"] == "next"


def test_several_cards_otherwise_read_planned():
    r = several("done", "inbox")
    assert (r["status"], r["progress"]) == ("planned", {"done": 1, "total": 2})


def test_done_cards_alone_never_make_a_stop_in_flight():
    assert several("done", "done", "inbox")["status"] == "planned"
    assert several("done", "done", "next")["status"] == "next"


def test_a_parked_card_among_several_is_live_and_reads_planned():
    r = several("done", "parked")
    assert (r["status"], r["progress"]) == ("planned", {"done": 1, "total": 2})


def test_a_dropped_card_leaves_the_count():
    r = several("done", "dismissed")
    assert (r["status"], r["progress"]) == ("done", {"done": 1, "total": 1})
    r = several("doing", "stale", "done")
    assert (r["status"], r["progress"]) == ("in_flight", {"done": 1, "total": 2})


def test_a_stop_reads_dropped_only_when_every_card_behind_it_dropped():
    r = several("dismissed", "stale")
    assert (r["status"], r["progress"]["total"]) == ("dropped", 0)
    assert several("dismissed", "inbox")["status"] == "planned"


def test_a_section_link_means_this_plans_cards_in_that_section():
    cards = [
        card(1, "done", "step-1"),
        card(2, "doing", "step-1"),
        card(3, "next", "step-2"),
        card(4, "needs_me", "step-1", plan=OTHER_PLAN),
        card(5, "needs_me", None),
    ]
    r = resolved(["section:step-1"], cards, sections=["step-1", "step-2"])
    assert (r["status"], r["progress"]) == ("in_flight", {"done": 1, "total": 2})
    assert {c["id"] for c in r["cards"]} == {cards[0]["id"], cards[1]["id"]}


def test_links_union_their_cards_and_count_a_card_reached_twice_once():
    cards = [card(1, "done", "step-1"), card(2, "doing", "step-1"), card(3, "next", "step-2")]
    r = resolved([link(1), "section:step-1", link(3)], cards, sections=["step-1", "step-2"])
    assert r["progress"] == {"done": 1, "total": 3}
    assert sorted(c["id"] for c in r["cards"]) == sorted(c["id"] for c in cards)


def test_an_empty_section_reads_planned_with_no_cards_yet():
    r = resolved(["section:step-1"], [])
    assert (r["status"], r["by_hand"]) == ("planned", False)
    assert r["progress"] == {"done": 0, "total": 0}
    assert "no cards yet" in json.dumps(r)


def test_an_empty_section_keeps_a_hand_status_until_a_card_lands():
    r = resolved(["section:step-1"], [], status="next")
    assert (r["status"], r["by_hand"]) == ("next", True)
    landed = resolved(["section:step-1"], [card(1, "doing", "step-1")], status="next")
    assert (landed["status"], landed["by_hand"]) == ("in_flight", False)


def test_a_link_to_an_unknown_card_goes_to_problems_and_leaves_the_status():
    out = plan_map.resolve(stop_with([link(1), link(99)]), [card(1, "doing")], ["step-1"], PLAN)
    assert out["problems"] == [{"stop": "s", "link": link(99)}]
    r = out["stops"][0]["resolved"]
    assert (r["status"], r["progress"]) == ("in_flight", {"done": 0, "total": 1})


def test_a_stop_whose_only_link_dangles_reads_planned_not_an_error():
    out = plan_map.resolve(stop_with([link(99)]), [], ["step-1"], PLAN)
    assert out["problems"] == [{"stop": "s", "link": link(99)}]
    assert out["stops"][0]["resolved"]["status"] == "planned"


def test_a_section_a_later_save_removed_is_a_problem_and_its_cards_drop_out():
    cards = [card(1, "doing", "gone")]
    out = plan_map.resolve(stop_with(["section:gone"]), cards, ["step-1"], PLAN)
    assert out["problems"] == [{"stop": "s", "link": "section:gone"}]
    r = out["stops"][0]["resolved"]
    assert (r["status"], r["cards"]) == ("planned", [])


def test_a_clean_map_has_an_empty_problems_list():
    assert plan_map.resolve(base(), [card(1, "done")], ["step-1"], PLAN)["problems"] == []


def test_resolved_cards_carry_only_id_title_and_stage():
    full = card(1, "doing", "step-1", summary="long text", actions=[{"name": "x"}], rank=3)
    r = resolved([link(1)], [full])
    assert r["cards"] == [{"id": full["id"], "title": "Card 1", "stage": "doing"}]


def test_resolve_keeps_the_map_and_does_not_touch_its_input():
    m = base()
    out = plan_map.resolve(m, [card(1, "done")], ["step-1"], PLAN)
    assert m == base()
    assert out["lanes"] == base()["lanes"]
    assert out["edges"] == base()["edges"]
    assert [s["id"] for s in out["stops"]] == stop_ids(base())
    assert out["stops"][0]["status"] == "done"
    assert all("resolved" in s for s in out["stops"])


def test_a_resolved_map_is_the_input_with_resolved_and_problems_added():
    out = plan_map.resolve(base(), [], ["step-1"], PLAN)
    stripped = copy.deepcopy(out)
    stripped.pop("problems")
    for s in stripped["stops"]:
        s.pop("resolved")
    assert stripped == base()


UNHASHABLE = [["x"], [], {}, {"id": "here"}]
FOLLOWERS = [
    {"op": "put_stop", "stop": {"id": "new", "lane": "here", "title": "N"}},
    {"op": "put_lane", "lane": {"id": "mid", "name": "Middle"}},
    {"op": "put_edge", "edge": {"from": "triage", "to": "gemini"}},
    {"op": "remove", "id": "triage"},
]


def refused(start, *ops, reason="rewrite: whatever it takes"):
    with pytest.raises(MapError) as caught:
        plan_map.apply(start, list(ops), reason)
    assert caught.value.status == 422


def refused_or_valid(start, *ops):
    """A bad map may be refused or repaired, but whatever comes out must be a valid map."""
    try:
        out = plan_map.apply(start, list(ops), "rewrite: whatever it takes")
    except MapError as e:
        assert e.status == 422
        return
    assert plan_map.validate(out) is None


@pytest.mark.parametrize("lane", UNHASHABLE)
def test_a_stop_whose_lane_is_a_list_or_an_object_is_refused_not_a_crash(lane):
    invalid(with_stop(lane=lane))


@pytest.mark.parametrize("lane", UNHASHABLE)
def test_put_stop_with_a_list_or_object_lane_is_refused_for_a_new_stop_and_an_existing_one(lane):
    refused(base(), {"op": "put_stop", "stop": {"id": "new", "lane": lane, "title": "N"}})
    refused(base(), {"op": "put_stop", "stop": {"id": "gemini", "lane": lane}})


@pytest.mark.parametrize("end", ["from", "to"])
@pytest.mark.parametrize("bad", UNHASHABLE)
def test_put_edge_with_a_list_or_object_end_is_refused_not_a_crash(end, bad):
    edge = {"from": "triage", "to": "gemini"} | {end: bad}
    refused(base(), {"op": "put_edge", "edge": edge})


@pytest.mark.parametrize("bad", ["text", 7, [], [1], True])
def test_put_map_with_something_that_is_not_a_map_is_refused(bad):
    refused(None, {"op": "put_map", "map": bad})


@pytest.mark.parametrize("bad", ["text", 7, [], [1], True, None])
@pytest.mark.parametrize("follower", FOLLOWERS, ids=lambda op: op["op"])
def test_put_map_with_something_that_is_not_a_map_then_another_op_is_refused(bad, follower):
    refused(None, {"op": "put_map", "map": bad}, follower)
    refused(base(), {"op": "put_map", "map": bad}, follower)


@pytest.mark.parametrize("missing", ["lanes", "stops", "edges"])
@pytest.mark.parametrize("follower", FOLLOWERS, ids=lambda op: op["op"])
def test_put_map_missing_a_part_then_another_op_is_refused_or_repaired_not_a_crash(
    missing, follower
):
    partial = {k: v for k, v in base().items() if k != missing}
    refused_or_valid(None, {"op": "put_map", "map": partial}, follower)


@pytest.mark.parametrize("follower", FOLLOWERS, ids=lambda op: op["op"])
def test_a_stored_map_without_edges_is_refused_or_repaired_by_the_next_op_not_a_crash(follower):
    stored = {k: v for k, v in base().items() if k != "edges"}
    refused_or_valid(stored, follower)


def test_removing_a_stop_from_a_map_put_without_edges_is_refused_or_repaired():
    partial = {k: v for k, v in base().items() if k != "edges"}
    refused_or_valid(None, {"op": "put_map", "map": partial}, {"op": "remove", "id": "gemini"})
    refused_or_valid(None, {"op": "put_map", "map": partial}, {"op": "remove", "id": "a->b"})


@pytest.mark.parametrize(
    ("raw", "status"), [("dismissed", "dropped"), ("stale", "dropped"), ("parked", "planned")]
)
def test_a_section_whose_only_card_is_off_the_board_reads_that_cards_status(raw, status):
    r = resolved(["section:step-1"], [card(1, raw, "step-1")])
    assert (r["status"], r["by_hand"]) == (status, False)
    assert "no cards yet" not in json.dumps(r)


def test_a_section_with_a_live_card_and_a_dismissed_one_counts_only_the_live_one():
    cards = [card(1, "doing", "step-1"), card(2, "dismissed", "step-1")]
    r = resolved(["section:step-1"], cards)
    assert (r["status"], r["progress"]) == ("in_flight", {"done": 0, "total": 1})


def test_a_section_link_may_name_a_deduplicated_long_heading_id():
    heading = "word " * 30
    ids = [s["id"] for s in plan_text.sections("\n\n".join(f"## {heading}" for _ in range(10)))]
    assert len(ids[-1]) == 63
    assert plan_map.validate(with_stop(links=[f"section:{ids[-1]}"])) is None


@pytest.mark.parametrize("size", [63, 64])
def test_a_section_link_accepts_ids_up_to_64_characters(size):
    assert plan_map.validate(with_stop(links=["section:" + "a" * size])) is None


RESERVED = [("stop", "resolved"), ("map", "problems"), ("stop", "problems"), ("map", "resolved")]


def with_extras() -> dict:
    m = base()
    m["theme"] = {"dark": True, "levels": [1, 2]}
    m["lanes"][0]["colour"] = "teal"
    m["stops"][0]["pos"] = {"x": 1, "y": [2, 3]}
    m["stops"][1]["tags"] = ["a", "b"]
    m["edges"][0]["style"] = "dashed"
    return m


def test_extra_fields_on_the_map_a_lane_a_stop_and_an_edge_are_accepted():
    assert plan_map.validate(with_extras()) is None


def test_put_map_returns_extra_fields_exactly_as_written():
    assert apply(None, {"op": "put_map", "map": with_extras()}) == with_extras()


def test_validate_leaves_extra_fields_alone():
    m = with_extras()
    plan_map.validate(m)
    assert m == with_extras()


def test_put_stop_merges_extra_fields_like_named_ones_and_null_clears_them():
    out = apply(with_extras(), {"op": "put_stop", "stop": {"id": "triage", "colour": "red"}})
    assert out["stops"][0]["pos"] == {"x": 1, "y": [2, 3]}
    assert out["stops"][0]["colour"] == "red"
    out = apply(out, {"op": "put_stop", "stop": {"id": "triage", "pos": None}})
    assert "pos" not in out["stops"][0]
    assert out["stops"][0]["colour"] == "red"


def test_put_stop_adds_a_new_stop_with_extra_fields():
    stop = {"id": "new", "lane": "here", "title": "N", "icon": "flag"}
    out = apply(base(), {"op": "put_stop", "stop": stop})
    assert out["stops"][-1] == stop


def test_put_lane_merges_extra_fields_and_null_clears_them():
    out = apply(with_extras(), {"op": "put_lane", "lane": {"id": "here", "width": 3}})
    assert out["lanes"][0]["colour"] == "teal"
    assert out["lanes"][0]["width"] == 3
    out = apply(out, {"op": "put_lane", "lane": {"id": "here", "colour": None}})
    assert "colour" not in out["lanes"][0]


def test_put_edge_merges_extra_fields_and_null_clears_them():
    edge = {"from": "triage", "to": "cards-true"}
    out = apply(with_extras(), {"op": "put_edge", "edge": edge | {"weight": 2}})
    assert out["edges"][0] == edge | {"style": "dashed", "weight": 2}
    out = apply(out, {"op": "put_edge", "edge": edge | {"style": None}})
    assert out["edges"][0] == edge | {"weight": 2}


def test_a_patch_that_changes_only_an_extra_field_is_a_change():
    out = apply(with_extras(), {"op": "put_stop", "stop": {"id": "gemini", "icon": "flag"}})
    assert out["stops"][2]["icon"] == "flag"


def test_extra_fields_count_toward_the_64_kib_cap():
    m = base()
    m["stops"][2]["blob"] = "x" * (64 * 1024)
    assert "64" in str(invalid(m)) or "size" in str(invalid(m)).lower()
    ok = base()
    ok["stops"][2]["blob"] = "x" * (32 * 1024)
    assert plan_map.validate(ok) is None


def test_extra_fields_count_toward_the_stop_and_lane_limits_like_any_other():
    m = {"lanes": [{"id": "l", "name": "L", "sub": "", "x": 1}], "stops": [], "edges": []}
    assert plan_map.validate(m) is None
    over = _wide(81)
    over["stops"][0]["x"] = 1
    invalid(over)


@pytest.mark.parametrize(("where", "key"), RESERVED)
def test_resolved_and_problems_are_reserved_and_refused_with_a_422(where, key):
    m = base()
    target = m if where == "map" else m["stops"][0]
    target[key] = {"status": "done"} if key == "resolved" else []
    invalid(m)


def test_put_stop_writing_resolved_is_refused():
    refused(base(), {"op": "put_stop", "stop": {"id": "gemini", "resolved": {"status": "done"}}})
    refused(
        base(),
        {"op": "put_stop", "stop": {"id": "n", "lane": "here", "title": "N", "resolved": {}}},
    )


def test_put_map_writing_problems_or_resolved_is_refused():
    refused(None, {"op": "put_map", "map": base() | {"problems": []}})
    m = base()
    m["stops"][0]["resolved"] = {"status": "done", "progress": {"done": 1, "total": 1}}
    refused(None, {"op": "put_map", "map": m})


def test_resolve_keeps_extra_fields_on_every_level():
    m = with_extras()
    out = plan_map.resolve(m, [card(1, "done")], ["step-1"], PLAN)
    assert m == with_extras()
    assert out["theme"] == m["theme"]
    assert out["lanes"] == m["lanes"]
    assert out["edges"] == m["edges"]
    assert out["stops"][0]["pos"] == {"x": 1, "y": [2, 3]}
    assert out["stops"][1]["tags"] == ["a", "b"]


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_an_extra_field_holding_nan_or_infinity_is_refused(value):
    assert "NaN" in str(invalid(with_stop(weight=value)))


def nested(depth: int) -> dict:
    value: dict = {}
    for _ in range(depth):
        value = {"x": value}
    return value


def test_extra_fields_may_nest_a_few_levels():
    plan_map.validate(with_stop(meta=nested(5)))


def test_an_extra_field_nested_past_the_limit_is_refused_not_a_crash():
    assert "deep" in str(invalid(with_stop(meta=nested(500))))


def test_ops_nested_past_the_limit_are_refused_before_they_are_copied():
    op = {"op": "put_stop", "stop": {"id": "extra", "lane": "here", "meta": nested(2000)}}
    with pytest.raises(MapError) as caught:
        plan_map.apply(base(), [op], "deep")
    assert caught.value.status == 422


def test_a_stops_needs_may_reach_60_characters_and_no_further():
    assert plan_map.validate(with_stop(needs="x" * 60)) is None
    invalid(with_stop(needs="x" * 61))


@pytest.mark.parametrize("bad", [7, True, [], {}], ids=repr)
def test_a_stops_needs_must_be_text(bad):
    invalid(with_stop(needs=bad))


@pytest.mark.parametrize("bad", ["", "Upper", "has space", "x" * 41, 7, []], ids=repr)
def test_a_stops_part_must_be_a_part_id(bad):
    assert plan_map.validate(with_stop(part="x" * 40)) is None
    invalid(with_stop(part=bad))


UNSTORABLE = {"a NUL": "\x00", "a high surrogate": "\ud800", "a low surrogate": "\udfff"}
CANT_HOLD = "can't hold a NUL or a lone surrogate"

PLACES = {
    "stop title": (lambda m, t: m["stops"][0].update(title=t), "stop 'triage' title"),
    "stop sub": (lambda m, t: m["stops"][0].update(sub=t), None),
    "stop note": (lambda m, t: m["stops"][0].update(note=t), None),
    "stop needs": (lambda m, t: m["stops"][0].update(needs=t), None),
    "lane name": (lambda m, t: m["lanes"][0].update(name=t), "a lane name"),
    "lane sub": (lambda m, t: m["lanes"][0].update(sub=t), None),
    "edge label": (lambda m, t: m["edges"][0].update(label=t), "an edge label"),
    "extra value on the map": (lambda m, t: m.update(theme=t), "a map"),
    "extra key on the map": (lambda m, t: m.update({t: 1}), "a map"),
    "extra value on a lane": (lambda m, t: m["lanes"][0].update(colour=t), "a map"),
    "extra value on an edge": (lambda m, t: m["edges"][0].update(style=t), "a map"),
    "extra key on a stop": (lambda m, t: m["stops"][0].update({t: 1}), "a map"),
    "nested extra value": (lambda m, t: m["stops"][0].update(meta={"x": [t]}), "a map"),
    "nested extra key": (lambda m, t: m["stops"][0].update(meta=[{t: None}]), "a map"),
}


@pytest.mark.parametrize("bad", UNSTORABLE.values(), ids=UNSTORABLE.keys())
@pytest.mark.parametrize(("put", "place"), PLACES.values(), ids=PLACES.keys())
def test_text_postgres_cannot_hold_is_refused_wherever_it_is(put, place, bad):
    m = base()
    put(m, f"a{bad}b")
    message = str(invalid(m))
    assert message.endswith(CANT_HOLD), message
    if place:
        assert message == f"{place} {CANT_HOLD}"


@pytest.mark.parametrize(("put", "place"), PLACES.values(), ids=PLACES.keys())
def test_other_unusual_text_is_still_accepted_in_the_same_places(put, place):
    m = base()
    put(m, "a\n\t\U0001f332 é b")
    assert plan_map.validate(m) is None


def needy(links=None, cards=(), status=None) -> str:
    m = stop_with(links, status)
    m["stops"][0]["needs"] = "a yes"
    out = plan_map.resolve(m, list(cards), ["step-1"], PLAN)
    return out["stops"][0]["resolved"]["status"]


@pytest.mark.parametrize(
    ("still_open", "finished", "stays"),
    [
        ({}, {"status": "done"}, "done"),
        ({"status": "next"}, {"status": "dropped"}, "dropped"),
        ({"status": "blocked"}, {"status": "done"}, "done"),
        (
            {"links": [link(1)], "cards": [card(1, "doing")]},
            {"links": [link(1)], "cards": [card(1, "done")]},
            "done",
        ),
        (
            {"links": [link(1)], "cards": [card(1, "inbox")]},
            {"links": [link(1)], "cards": [card(1, "dismissed")]},
            "dropped",
        ),
        ({"links": ["section:step-1"]}, {"status": "done"}, "done"),
        ({"links": [link(99)]}, {"status": "done"}, "done"),
    ],
    ids=[
        "no status",
        "hand next",
        "hand blocked",
        "linked card",
        "inbox card",
        "empty section",
        "dangling link",
    ],
)
def test_needs_makes_an_open_stop_needs_me_and_leaves_a_finished_one(still_open, finished, stays):
    assert needy(**still_open) == "needs_me"
    assert needy(**finished) == stays
