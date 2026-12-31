"""What waits for Pryce: `waits.kind` for one card, and the `waits` each project answer carries."""

from datetime import datetime

import pytest

from tests.waits_world import DAY, HOUR, World, stop

KEYS = {"kind", "card_id", "step", "part", "title", "short", "text", "since", "look", "by_hand"}


@pytest.fixture
def world(monkeypatch) -> World:
    return World(monkeypatch)


def kind(stage="next", next="", title="Do the thing", **fields):
    from app.board import waits

    card = {"stage": stage, "next": next, "title": title, "plan_id": None, "plan_active": False}
    return waits.kind(card | {"pr": {"state": "open", "checks": None}} | fields)


@pytest.mark.parametrize(
    "pr, found",
    [
        (None, "answer"),
        ({"state": "closed", "checks": None}, "answer"),
        ({"state": "merged", "checks": None}, "answer"),
        ({"state": "draft", "checks": None}, "answer"),
        ({"state": "open", "checks": {"state": "failing"}}, "answer"),
        ({"state": "open", "checks": {"state": "running"}}, "merge"),
    ],
    ids=["no_pr", "closed", "merged", "draft", "failing", "running"],
)
def test_a_merge_needs_an_open_pull_request_that_is_no_draft_and_not_failing(pr, found):
    assert kind("needs_me", "Ready to merge", pr=pr) == found


PLAN = {"next": "Plan to approve", "plan_id": "p1", "plan_active": True}


@pytest.mark.parametrize("stage", ["done", "inbox"])
@pytest.mark.parametrize(
    "fields",
    [{"next": "Ready to merge"}, {"title": "Hand steps"}, PLAN],
    ids=["merge", "hand", "plan"],
)
def test_a_done_or_inbox_card_never_waits(stage, fields):
    assert kind(stage, **fields) is None


def test_a_card_that_needs_pryce_and_is_ready_to_merge_is_a_merge():
    assert kind("needs_me", "Ready to merge") == "merge"


@pytest.mark.parametrize(
    "reason",
    [
        "Approve the job",
        "Answer its question",
        "Resume it or cancel it",
        "The job stopped; retry or dismiss it",
        "Cancelled; retry or dismiss it",
        "Finished with no PR; read the result",
        "Draft PR: tests were failing",
        "CI still failing after the fix-ups",
        "No CI result; check the PR",
        "PR closed without merging",
    ],
)
def test_any_other_card_that_needs_pryce_is_an_answer(reason):
    assert kind("needs_me", reason) == "answer"


@pytest.mark.parametrize(
    "fields, found",
    [
        ({"next": "Ready to merge"}, "merge"),
        ({"next": "Approve the job"}, "answer"),
        (PLAN, "answer"),
    ],
    ids=["over_hand_merge", "over_hand_answer", "over_plan"],
)
def test_needing_pryce_comes_before_the_hand_and_plan_rules(fields, found):
    assert kind("needs_me", title="Hand steps", **fields) == found


@pytest.mark.parametrize("stage", ["next", "doing"])
@pytest.mark.parametrize("title", ["Hand steps", "hand step", "HAND STEPS"])
def test_an_open_hand_steps_card_is_done_by_hand(stage, title):
    assert kind(stage, title=title) == "hand"


@pytest.mark.parametrize(
    "title",
    ["Hand steps for the gate", "Do the hand steps", "Handsteps", "Hand-steps", "Hand"],
)
def test_a_title_that_is_not_exactly_hand_steps_does_not_wait(title):
    assert kind("next", title=title) is None


def test_a_hand_steps_card_with_a_plan_to_approve_is_hand_first():
    assert kind("next", title="Hand steps", **PLAN) == "hand"


def test_a_card_with_an_active_plan_to_approve_is_a_plan():
    assert kind("next", **PLAN) == "plan"


@pytest.mark.parametrize(
    "fields",
    [
        PLAN | {"plan_id": None},
        PLAN | {"plan_active": False},
        PLAN | {"next": "Ready to start"},
        PLAN | {"next": "Plan changed since approval"},
    ],
    ids=["no_plan", "plan_not_active", "approved", "changed_since_approval"],
)
def test_a_next_card_waits_only_on_an_active_plan_to_approve(fields):
    assert kind("next", **fields) is None


def test_a_card_that_does_not_say_its_plan_is_active_is_not_a_plan():
    from app.board import waits

    card = {"stage": "next", "next": "Plan to approve", "title": "A card", "plan_id": "p1"}
    assert waits.kind(card) is None


@pytest.mark.parametrize(
    "stage, reason",
    [
        ("doing", "Ready to merge"),
        ("next", "Ready to merge"),
        ("doing", "Checks failing"),
        ("doing", "Started; waiting for an orchestrator"),
        ("next", "Ready to start"),
    ],
)
def test_a_card_that_does_not_need_pryce_does_not_wait(stage, reason):
    assert kind(stage, reason) is None


def at(entry: dict) -> datetime | None:
    return entry["since"] and datetime.fromisoformat(entry["since"])


def brief(entries: list[dict]) -> list[tuple]:
    return [(e["kind"], e["card_id"]) for e in entries]


def four_cards(world: World, step: str) -> dict[str, str]:
    return {
        "merge": world.merge("merge", step, ago=2 * HOUR),
        "answer": world.answer("answer", step, ago=3 * HOUR),
        "hand": world.hand("hand", step, ago=4 * HOUR),
        "plan": world.plan("plan", step, ago=5 * HOUR),
    }


async def test_all_three_answers_carry_every_wait_with_its_card(world):
    step = world.project("garden")
    cards = four_cards(world, step)
    titles = {
        "merge": "Do the merge",
        "answer": "Do the answer",
        "hand": "Hand steps",
        "plan": "Do the plan",
    }
    ages = {"merge": 2, "answer": 3, "hand": 4, "plan": 5}
    for found in await world.everywhere("garden"):
        assert [e["kind"] for e in found] == ["hand", "answer", "merge", "plan"]
        for entry in found:
            name = entry["kind"]
            assert set(entry) == KEYS
            assert (entry["card_id"], entry["title"]) == (cards[name], titles[name])
            assert entry["short"] == ("Things only you can do" if name == "hand" else None)
            assert (entry["part"], entry["step"]) == (None, step)
            assert at(entry) == world.now - ages[name] * HOUR


@pytest.mark.parametrize("own", [None, "A name of its own"])
async def test_a_hand_wait_is_named_things_only_you_can_do_whatever_the_cards_name(world, own):
    world.hand("hand", world.project("garden"), short=own, short_for="Hand steps")
    for found in await world.everywhere("garden"):
        [entry] = found
        assert (entry["kind"], entry["short"]) == ("hand", "Things only you can do")


async def test_a_wait_carries_its_cards_short_name(world):
    step = world.project("garden")
    title = "A long title nobody would read"
    world.merge("merge", step, title=title, short="The pond holds water", short_for=title)
    for found in await world.everywhere("garden"):
        [entry] = found
        assert (entry["title"], entry["short"]) == (title, "The pond holds water")


async def test_the_four_that_wait_come_before_plans_oldest_first_and_undated_last(world):
    step = world.project("garden", road="garden-road")
    old_plan = world.plan("old_plan", step, ago=20 * DAY)
    new_plan = world.plan("new_plan", step, ago=DAY)
    merge = world.merge("merge", step, ago=2 * HOUR)
    answer = world.answer("answer", step, ago=3 * DAY)
    hand = world.hand("hand", step, ago=DAY)
    world.road("garden-road", stop("gate", needs="Choose a colour"))
    for found in await world.everywhere("garden"):
        assert brief(found) == [
            ("answer", answer),
            ("hand", hand),
            ("merge", merge),
            ("say", None),
            ("plan", old_plan),
            ("plan", new_plan),
        ]


async def test_cards_that_are_not_waiting_are_not_listed(world):
    step = world.project("garden")
    world.card("ready", step)
    world.card("being_built", step, session_label="work")
    world.card("finished", step, status="done", decided_at=world.now - DAY)
    world.worked("running", step, status="running")
    world.plan("shelved_plan", step, active=False)
    world.merge("checking", step, checks="running")
    assert await world.everywhere("garden") == ([], [], [])


async def test_each_project_lists_only_its_own_cards(world):
    mine = world.merge("mine", world.project("garden"))
    theirs = world.merge("theirs", world.project("orchard"))
    world.project("bare")
    world.merge("loose")
    assert brief(await world.listed("garden")) == [("merge", mine)]
    assert brief(await world.listed("orchard")) == [("merge", theirs)]
    assert await world.listed("bare") == []


async def test_a_paused_project_still_carries_its_waits(world):
    card = world.merge("merge", world.project("shelved", state="paused"))
    for found in await world.everywhere("shelved"):
        assert brief(found) == [("merge", card)]


async def test_on_a_dropped_step_only_a_merge_or_an_answer_still_waits(world):
    world.project("garden")
    gone = world.step("garden", state="dropped")
    merge = world.merge("merge", gone, ago=HOUR)
    answer = world.answer("answer", gone, ago=2 * HOUR)
    world.hand("hand", gone)
    world.plan("plan", gone)
    for found in await world.everywhere("garden"):
        assert brief(found) == [("answer", answer), ("merge", merge)]


async def test_a_part_and_a_step_are_the_ones_the_map_answer_gives_the_card(world):
    step = world.project("garden", parts=["place", "base"], road="garden-road")
    own = world.merge("own", step, part="place")
    on_road = world.merge("on_road", step)
    world.road("garden-road", stop("gate", on_road, part="base"))
    listed, project, mapped = await world.everywhere("garden")
    cards = {c["id"]: c for c in (await world.mapped("garden"))["cards"]}
    assert (cards[own]["part"], cards[on_road]["part"]) == ("place", "base")
    assert (cards[own]["step"], cards[on_road]["step"]) == (None, "gate")
    for found, steps in (
        (listed, {own: step, on_road: step}),
        (project, {own: step, on_road: step}),
        (mapped, {own: None, on_road: "gate"}),
    ):
        by_card = {e["card_id"]: e for e in found}
        assert {i: e["part"] for i, e in by_card.items()} == {own: "place", on_road: "base"}
        assert {i: e["step"] for i, e in by_card.items()} == steps


async def test_a_map_with_no_road_names_the_workstream_as_the_step(world):
    step = world.project("garden", parts=["place"])
    world.merge("merge", step, part="place")
    [entry] = (await world.mapped("garden"))["waits"]
    assert (entry["step"], entry["part"]) == (step, "place")


def a_say(sid: str, text: str) -> dict:
    return {
        "kind": "say",
        "card_id": None,
        "step": sid,
        "title": f"Stop {sid}",
        "short": None,
        "text": text,
        "since": None,
        "look": [],
        "by_hand": False,
    }


def without_part(entries: list[dict]) -> list[dict]:
    return [{k: v for k, v in e.items() if k != "part"} for e in entries]


async def says(world: World) -> None:
    for found in await world.everywhere("garden"):
        assert all(set(e) == KEYS for e in found)
        assert without_part(found) == [a_say("gate", "Choose a colour")]


async def silent(world: World) -> None:
    assert await world.everywhere("garden") == ([], [], [])


def gate(*cards, **fields) -> dict:
    return stop("gate", *cards, needs="Choose a colour", **fields)


@pytest.fixture
def road(world):
    world.project("garden", road="garden-road")

    def draw(*stops, edges=()):
        world.road("garden-road", *stops, edges=edges)

    return draw


async def test_an_open_stop_that_needs_pryce_waits(world, road):
    road(gate())
    await says(world)


async def test_a_stop_behind_an_open_one_is_later_and_does_not_wait(world, road):
    road(stop("dig"), gate(), edges=[("dig", "gate")])
    await silent(world)


async def test_a_stop_behind_a_finished_one_waits(world, road):
    road(stop("dig", status="done"), gate(), edges=[("dig", "gate")])
    await says(world)


@pytest.mark.parametrize("status", ["done", "dropped"])
async def test_a_stop_that_is_not_open_does_not_wait(world, road, status):
    road(gate(status=status))
    await silent(world)


async def test_a_stop_that_says_no_need_does_not_wait(world, road):
    road(stop("gate"))
    await silent(world)


async def test_a_stop_whose_card_is_not_waiting_still_waits(world, road):
    card = world.card("ready", str(world.steps[0]["id"]))
    road(gate(card))
    await says(world)


@pytest.mark.parametrize("make, found", [("merge", "merge"), ("hand", "hand")])
async def test_a_stop_whose_card_already_waits_adds_nothing(world, road, make, found):
    card = getattr(world, make)("waiting", str(world.steps[0]["id"]))
    road(gate(card))
    for entries in await world.everywhere("garden"):
        assert brief(entries) == [(found, card)]


async def test_a_say_alone_does_not_put_the_project_under_you(world, road):
    road(gate())
    project = await world.one("garden")
    assert [e["kind"] for e in project["waits"]] == ["say"]
    assert project["lines"]["group"] != "you"


async def test_a_stop_on_a_plan_to_approve_still_says_its_need(world, road):
    card = world.plan("plan", str(world.steps[0]["id"]))
    road(gate(card))
    for found in await world.everywhere("garden"):
        assert brief(found) == [("say", None), ("plan", card)]


async def test_a_stop_on_another_projects_waiting_card_still_says_its_need(world, road):
    road(gate(world.merge("theirs", world.project("orchard"))))
    await says(world)


async def test_a_stop_on_a_card_that_is_not_listed_still_says_its_need(world, road):
    road(gate(world.hand("hand", world.step("garden", state="dropped"))))
    await says(world)


async def test_on_the_map_a_say_on_a_step_the_road_does_not_draw_has_no_step(world, road):
    road(gate(), *[stop(f"other{i}") for i in range(14)])
    listed, project, mapped = await world.everywhere("garden")
    assert [e["step"] for e in listed + project] == ["gate", "gate"]
    assert [(e["kind"], e["step"]) for e in mapped] == [("say", None)]


async def test_a_plan_alone_does_not_put_the_project_under_you(world):
    card = world.plan("plan", world.project("garden"))
    project = await world.one("garden")
    assert brief(project["waits"]) == [("plan", card)]
    assert project["lines"]["group"] != "you"


def test_a_done_card_that_did_not_go_live_waits_as_a_merge():
    assert kind("done", not_live=True) == "merge"
    assert kind("done", not_live=False) is None
    assert kind("inbox", not_live=False) is None


def snapshot(world: World) -> dict:
    [found] = world.snaps.values()
    return found


def flagged(*flags: str, checks: str = "passing", **fields):
    def change(snap: dict) -> None:
        snap.update(fields)
        snap["checks"] = snap["checks"] | {"state": checks, "flags": list(flags)}

    return change


@pytest.mark.parametrize(
    "verdict, change, look, by_hand",
    [
        ("approve", flagged(), [], False),
        ("approve_with_nits", flagged(additions=1999), [], False),
        (None, flagged(), ["unreviewed"], False),
        ("approve", flagged("conflict"), ["conflict"], False),
        ("approve", flagged("protected"), ["protected"], False),
        ("approve", flagged(additions=2000), ["large"], False),
        (None, flagged("undo"), ["undo"], False),
        ("approve", flagged("by_hand"), [], True),
        (
            None,
            flagged("by_hand", "protected", "conflict", additions=4775),
            ["conflict", "protected", "unreviewed", "large"],
            True,
        ),
    ],
    ids=[
        "clean",
        "nits",
        "unreviewed",
        "conflict",
        "protected",
        "large",
        "undo",
        "by_hand",
        "together",
    ],
)
async def test_a_merge_wait_says_what_to_look_at_from_the_last_snapshot(
    world, verdict, change, look, by_hand
):
    world.merge("merge", world.project("garden"), verdict=verdict)
    change(snapshot(world))
    for found in await world.everywhere("garden"):
        [entry] = found
        assert (entry["kind"], entry["look"], entry["by_hand"]) == ("merge", look, by_hand)


async def test_a_snapshot_taken_before_there_were_flags_still_reads(world):
    world.merge("merge", world.project("garden"), verdict="approve")
    assert "flags" not in snapshot(world)["checks"]
    for found in await world.everywhere("garden"):
        [entry] = found
        assert (entry["look"], entry["by_hand"]) == ([], False)


async def test_only_a_merge_wait_has_anything_to_look_at(world):
    cards = four_cards(world, world.project("garden"))
    for found in await world.everywhere("garden"):
        others = [e for e in found if e["card_id"] != cards["merge"]]
        assert len(others) == 3
        assert all((e["look"], e["by_hand"]) == ([], False) for e in others)


async def test_cards_say_whether_they_open_the_merge_view_and_whether_they_went_live(world):
    from app.board import service

    merge = world.merge("merge", world.project("garden"))
    bare = world.card("ready")
    found = {c["id"]: c for c in await service.cards(all_done=True)}
    assert (found[merge]["merges"], found[merge]["not_live"]) == (True, False)
    assert (found[bare]["merges"], found[bare]["not_live"]) == (False, False)
