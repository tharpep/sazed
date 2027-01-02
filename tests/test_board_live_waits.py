"""GET /board/live reads what waits from the projects, and names each row's act and project."""

from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from app.board import dispatch, live
from app.board.command import summary as command_summary
from tests.test_board_live import assemble, command, session
from tests.waits_world import DAY, HOUR, World, stop, uid


@pytest.fixture
def world(monkeypatch) -> World:
    return World(monkeypatch)


async def feed() -> dict:
    payload = await live.summary()
    assert payload["degraded"] == []
    return payload


def by_act(rows: list[dict]) -> dict[str, dict]:
    found = {r["act"]: r for r in rows}
    assert len(found) == len(rows), "a wait has two rows"
    return found


def shown(row: dict) -> tuple:
    return row["kind"], row["title"], row["source"], row["ref"], row["blocking"]


def at(row: dict) -> datetime | None:
    return row["since"] and datetime.fromisoformat(row["since"])


def every_kind(world: World, step: str | None) -> dict[str, str]:
    return {
        "merge": world.merge("merge", step, ago=2 * HOUR),
        "answer": world.answer("answer", step, ago=3 * HOUR),
        "hand": world.hand("hand", step, ago=4 * HOUR),
        "plan": world.plan("plan", step, ago=5 * HOUR),
    }


def expected(cards: dict[str, str]) -> dict[str, tuple]:
    """What each card's row shows, on a project or off one."""
    return {
        "merge": ("card", "Ready to merge", "Do the merge", {"card_id": cards["merge"]}, False),
        "answer": (
            "card",
            "The job stopped; retry or dismiss it",
            "Do the answer",
            {"card_id": cards["answer"]},
            False,
        ),
        "plan": (
            "plan",
            "Do the plan",
            "plan",
            {"card_id": cards["plan"], "plan_id": str(uid("plan:plan"))},
            False,
        ),
    }


def check_every_kind(world: World, rows: dict, cards: dict, project: str | None) -> None:
    for act, row in expected(cards).items():
        assert shown(rows[act]) == row, act
    hand = rows["hand"]
    assert (hand["kind"], hand["source"], hand["ref"], hand["blocking"]) == (
        "card",
        "Hand steps",
        {"card_id": cards["hand"]},
        False,
    )
    for act, hours in (("merge", 2), ("answer", 3), ("hand", 4), ("plan", 5)):
        assert (rows[act]["project"], rows[act]["part"]) == (project, None), act
        assert at(rows[act]) == world.now - hours * HOUR, act


async def test_an_active_projects_waits_are_the_card_and_plan_rows(world):
    cards = every_kind(world, world.project("garden"))
    rows = by_act((await feed())["needs_you"])
    assert set(rows) == {"merge", "answer", "hand", "plan"}
    check_every_kind(world, rows, cards, "garden")


async def test_cards_on_no_project_are_kept_by_the_same_rules(world):
    cards = every_kind(world, None)
    world.card("ready")
    rows = by_act((await feed())["needs_you"])
    assert set(rows) == {"merge", "answer", "hand", "plan"}
    check_every_kind(world, rows, cards, None)


@pytest.mark.parametrize("project", ["garden", None], ids=["on_a_project", "on_none"])
async def test_a_merge_row_says_what_to_look_at_and_whether_you_deploy(world, project):
    world.merge("merge", project and world.project(project))
    [snap] = world.snaps.values()
    snap["checks"] = snap["checks"] | {"flags": ["by_hand", "protected"]}
    merge = by_act((await feed())["needs_you"])["merge"]
    assert (merge["look"], merge["by_hand"]) == (["protected", "unreviewed"], True)


async def test_a_job_card_waiting_for_approval_is_an_answer_on_no_project(world):
    card = world.loose_job("tidy", ago=3 * HOUR)
    [row] = (await feed())["needs_you"]
    assert shown(row) == (
        "card",
        "Approve the job",
        "Job for the tidy",
        {"card_id": card},
        True,
    )
    assert (row["act"], row["project"], row["part"]) == ("answer", None, None)


async def test_a_say_row_is_the_need_under_the_stops_title(world):
    world.project("garden", road="garden-road")
    world.road("garden-road", stop("gate", needs="Choose a colour"))
    [row] = (await feed())["needs_you"]
    assert (row["kind"], row["act"], row["title"], row["source"], row["ref"]) == (
        "card",
        "say",
        "Choose a colour",
        "Stop gate",
        {},
    )
    assert (row["project"], row["since"]) == ("garden", None)


async def test_a_row_carries_its_cards_name_and_part(world):
    step = world.project("garden", parts=["place"])
    title = "A long title nobody would read"
    named = {"short": "The pond holds water", "short_for": title, "title": title}
    world.merge("merge", step, part="place", **named)
    [row] = (await feed())["needs_you"]
    assert (row["source"], row["source_short"]) == (title, "The pond holds water")
    assert (row["project"], row["part"]) == ("garden", "place")


async def test_a_project_names_the_parts_that_waits_are_on_in_its_maps_order(world):
    step = world.project("garden", parts=["shed", "place", "pond"])
    for name, part in (("one", "pond"), ("two", "shed"), ("three", "shed"), ("four", None)):
        world.merge(name, step, part=part)
    world.project("quiet", parts=["shed"])
    world.project("plain")
    listed = {p["slug"]: p["parts"] for p in (await feed())["projects"]}
    assert listed == {
        "garden": [{"id": "shed", "name": "Shed"}, {"id": "pond", "name": "Pond"}],
        "quiet": [],
        "plain": [],
    }


@pytest.mark.parametrize(
    "resting", [{"state": "paused"}, {"age": 90 * DAY}], ids=["paused", "parked"]
)
async def test_a_resting_project_sends_no_card_or_plan_rows(world, resting):
    step = world.project("shelved", road="shelved-road", **resting)
    every_kind(world, step)
    world.road("shelved-road", stop("gate", needs="Choose a colour"))
    assert (await world.one("shelved"))["tier"] != "active"
    assert (await feed())["needs_you"] == []


async def test_a_resting_projects_question_is_still_a_job_row(world):
    card = world.asking("asking", world.project("shelved", state="paused"))
    [row] = (await feed())["needs_you"]
    assert (row["kind"], row["title"], row["ref"]["card_id"]) == ("job", "Merge or squash?", card)


async def test_a_job_asking_has_one_row_and_it_stays_a_job_row(world):
    card = world.asking("asking", world.project("garden"))
    [row] = (await feed())["needs_you"]
    assert (row["kind"], row["ref"]) == ("job", {"card_id": card, "job_id": str(uid("job:asking"))})
    assert {"act", "project", "part"} <= set(row)


async def test_held_actions_and_confirmations_name_no_act_project_or_part(world, monkeypatch):
    async def held():
        return [{"id": "h1", "title": "Restart a container", "created_at": world.now}]

    async def waiting():
        return 2

    monkeypatch.setattr(live.record, "pending_held", held)
    monkeypatch.setattr(live.record, "confirmations_pending", waiting)
    rows = (await feed())["needs_you"]
    assert [r["kind"] for r in rows] == ["held", "confirmations"]
    for row in rows:
        assert (row["act"], row["project"], row["part"]) == (None, None, None)


def homes(rows: list[dict]) -> dict:
    return {act: (r["ref"]["card_id"], r["project"]) for act, r in by_act(rows).items()}


async def test_a_failed_projects_read_still_shows_the_waits_on_no_project(world, monkeypatch):
    step = world.project("garden")
    merge, hand = world.merge("merge", step), world.hand("hand", step)

    async def down(*args, **kwargs):
        raise RuntimeError("projects are down")

    monkeypatch.setattr(live.projects, "list_projects", down)
    payload = await live.summary()
    assert payload["degraded"] == ["projects"]
    assert homes(payload["needs_you"]) == {"merge": (merge, None), "hand": (hand, None)}


@pytest.mark.parametrize("state", ["done", "dropped"])
async def test_a_wait_on_a_finished_project_shows_with_no_project(world, state):
    card = world.merge("merge", world.project("old", state=state))
    assert homes((await feed())["needs_you"]) == {"merge": (card, None)}


async def test_a_dropped_steps_merge_and_answer_reach_the_feed(world):
    world.project("garden")
    gone = world.step("garden", state="dropped")
    merge, answer = world.merge("merge", gone), world.answer("answer", gone)
    world.hand("hand", gone)
    world.plan("plan", gone)
    found = homes((await feed())["needs_you"])
    assert found == {"merge": (merge, "garden"), "answer": (answer, "garden")}


@pytest.mark.parametrize("project", ["garden", None])
async def test_an_open_dispatch_row_names_the_project_its_plan_runs(world, monkeypatch, project):
    plan = {"plan": "plan-a", "project": project, "repo": None, "tasks": [{"id": "t1"}]}
    row = {"plan": "plan-a", "task": "t1", "state": "running", "line": "Digging", "meta": {}}
    rows = [row | {"ts": world.now.timestamp() - 60, "received_at": world.now}]
    for name, value in (
        ("plan_rows", [plan]),
        ("rows_for", rows),
        ("steps_since", {}),
        ("heartbeats", {}),
        ("finished_since", []),
    ):
        monkeypatch.setattr(dispatch, name, AsyncMock(return_value=value))
    [unit] = (await feed())["open"]
    assert (unit["kind"], unit["project"]) == ("dispatch", project)


async def test_one_poll_reads_the_projects_once(world):
    every_kind(world, world.project("garden"))
    await feed()
    assert world.project_reads == 1


async def test_an_open_job_row_names_the_project_of_its_card(world):
    world.worked("dig", world.project("garden"), status="running")
    world.worked("rake", world.project("shelved", state="paused"), status="running")
    world.loose_job("sweep", status="running")
    rows = {u["id"]: u["project"] for u in (await feed())["open"]}
    assert rows == {
        str(uid("job:dig")): "garden",
        str(uid("job:rake")): "shelved",
        str(uid("job:sweep")): None,
    }


def test_an_open_session_row_names_the_project_of_its_card():
    homed = session("s1", project={"slug": "garden", "title": "Garden"})
    payload = assemble(command=command(sessions=[homed, session("s2")]))
    assert {u["id"]: u["project"] for u in payload["open"]} == {"s1": "garden", "s2": None}


def ring(*kinds: str, step_status: str | None = "next", **progress) -> dict:
    """One project's ring entry: its one step, by status and card counts, and what it waits on."""
    steps = []
    if step_status:
        counts = {"done": 0, "in_flight": 0, "needs_me": 0, "next": 0, "total": 3} | progress
        steps = [
            {"position": 1, "title": "Feed", "status": step_status, "progress": counts},
        ]
    waits = [{"kind": k, "card_id": None, "since": None} for k in kinds]
    row = {"slug": "board", "title": "Board", "tier": "active", "state": "active"}
    return live._project(row | {"workstreams": steps, "waits": waits})


SHOWN = {"position": 1, "title": "Feed", "done": 0, "total": 3}


@pytest.mark.parametrize("kind", ["merge", "answer", "hand", "say"])
@pytest.mark.parametrize(
    "progress",
    [{"needs_me": 1}, {"in_flight": 1}, {"next": 1}, {}],
    ids=["needs_me", "in_flight", "next", "none"],
)
def test_a_project_with_something_waiting_needs_you_and_shows_the_same_step(kind, progress):
    found = ring("plan", kind, **progress)
    assert (found["state"], found["step"]) == ("needs_you", SHOWN)


@pytest.mark.parametrize("kinds", [(), ("plan",)], ids=["nothing", "a_plan"])
@pytest.mark.parametrize(
    "progress, state",
    [
        ({"needs_me": 1, "in_flight": 1, "next": 1}, "running"),
        ({"needs_me": 1, "next": 1}, "ready"),
        ({"needs_me": 1}, "quiet"),
        ({"in_flight": 1}, "running"),
        ({"next": 1}, "ready"),
        ({}, "quiet"),
    ],
)
def test_without_a_wait_the_steps_cards_never_say_needs_you(kinds, progress, state):
    found = ring(*kinds, step_status="needs_me", **progress)
    assert (found["state"], found["step"]) == (state, SHOWN)


@pytest.mark.parametrize("kind", ["hand", "say"])
def test_a_wait_with_no_current_step_still_needs_you(kind):
    assert ring(kind, step_status=None)["state"] == "needs_you"
    assert ring(kind, step_status="blocked")["state"] == "needs_you"
    assert ring(kind, step_status=None)["step"] is None


async def test_a_waiting_job_reads_with_its_choices(world):
    world.asking("pick", world.project("garden"), "Which?", choices=("Merge", "Squash"))
    world.asking("open", world.project("shed"), "Why?")
    world.answer("broke", world.project("barn"))
    needs = (await command_summary())["needs"]
    assert {n["question"]: n["choices"] for n in needs} == {
        "Which?": ["Merge", "Squash"],
        "Why?": [],
        None: [],
    }
