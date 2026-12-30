"""Sazed answering comments without Postgres: page, plan, the model request, the loop, the route.

The rules that need rows are in tests/db/test_comment_answers.py.
"""

import asyncio
import copy
import importlib
import inspect
import json
import uuid
from unittest.mock import AsyncMock, MagicMock

import anthropic
import httpx
import httpx2
import pytest
import pytest_asyncio

from app import db, main
from app.agent import client as agent_client
from app.board import project_map
from app.config import settings
from tests.test_comment_routes import KEY, NoRows

KINDS = {"rename", "reword", "add_box", "move_box", "place", "file_card"}
CHANGE_FIELDS = {"kind", "box", "text", "name", "inside", "card"}
ANSWER = {"answer": "It holds the pins.", "ask": None, "changes": [], "press": None}
UNDO = f"/board/comments/{uuid.uuid4()}/undo"


def sazed():
    """The module under test, imported at the call so that its absence fails tests one by one."""
    return importlib.import_module("app.board.comment_answers")


GATE = "item:0a1b2c3d-0000-4000-8000-000000000001"
BENCH = "item:4e5f6a7b-0000-4000-8000-000000000002"
POST = "item:8c9d0e1f-0000-4000-8000-000000000003"
STEP = "5e000000-0000-4000-8000-000000000004"
MAP = {
    "parts": [
        {"id": "place", "name": "Places", "what": "Where things are", "now": ["Shows a pin"]},
        {"id": "path", "name": "Paths", "what": "How you get there"},
        {"id": "pin", "name": "Pins", "what": "Marks on the map", "in": "place"},
        {"id": "sign", "name": "Signs", "what": "Words by the way", "at": "left"},
    ],
    "links": ["place > path"],
}


def card(card_id, title, *, short=None, status="next", part=None, step=STEP) -> dict:
    return {
        "id": card_id,
        "title": title,
        "short": short,
        "stage": "done" if status == "done" else "next",
        "status": status,
        "done_at": None,
        "part": part,
        "step": step,
    }


def drawn(the_map=MAP) -> dict:
    """A project's page in the shape `projects.get_map` returns."""
    step = {
        "id": STEP,
        "n": 1,
        "title": "A first walk",
        "sub": "",
        "note": "n" * 500,
        "status": "next",
        "needs": None,
        "later": False,
        "waits_for": [],
        "parts": ["path"],
        "cards": [GATE, BENCH, POST],
        "done": 1,
        "total": 3,
    }
    return {
        "slug": "trail-map",
        "title": "Trail Map",
        "summary": "Walks near home",
        "version": 3,
        "saved_at": None,
        "map": copy.deepcopy(the_map),
        "road": {"plan": None, "steps": [step]},
        "past": [],
        "cards": [
            card(GATE, "fix(gate): oil hinge", short="The gate is quiet", part="path"),
            card(BENCH, "Mend the bench"),
            card(POST, "Paint the post", status="done", step=None),
        ],
        "problems": [],
    }


def comment(text="Why this one?", **fields) -> dict:
    return {
        "id": str(uuid.uuid4()),
        "project": "trail-map",
        "on": {"kind": "part", "id": "place", "name": "Places"},
        "text": text,
        "reader": "sazed",
        "state": "working",
        "answer": None,
        "choices": None,
        "picked": None,
        "changes": [],
        "press": None,
        "by": None,
        "undone": False,
        "closed": False,
    } | fields


def test_the_user_message_is_the_comment_and_the_page():
    sent = json.loads(sazed().page(comment(), drawn()))
    assert sent["comment"] == "Why this one?"
    assert sent["on"] == {"kind": "part", "id": "place", "name": "Places"}
    assert not sent.get("earlier")
    assert sent["page"] == {
        "project": {"name": "Trail Map", "summary": "Walks near home"},
        "boxes": [
            {
                "id": "place",
                "name": "Places",
                "line": "Where things are",
                "inside": None,
                "works_today": ["Shows a pin"],
            },
            {
                "id": "path",
                "name": "Paths",
                "line": "How you get there",
                "inside": None,
                "works_today": [],
            },
            {
                "id": "pin",
                "name": "Pins",
                "line": "Marks on the map",
                "inside": "place",
                "works_today": [],
            },
            {
                "id": "sign",
                "name": "Signs",
                "line": "Words by the way",
                "inside": None,
                "works_today": [],
            },
        ],
        "links": ["place > path"],
        "steps": [
            {
                "id": STEP,
                "title": "A first walk",
                "note": "n" * 300,
                "status": "next",
                "needs": None,
                "on": ["path"],
            }
        ],
        "cards": [
            {
                "id": "0a1b2c3d",
                "title": "The gate is quiet",
                "status": "next",
                "on": "path",
                "step": STEP,
            },
            {
                "id": "4e5f6a7b",
                "title": "Mend the bench",
                "status": "next",
                "on": None,
                "step": STEP,
            },
        ],
    }


def test_a_project_without_a_map_shows_no_boxes():
    page = json.loads(sazed().page(comment(), drawn(None)))["page"]
    assert (page["boxes"], page["links"]) == ([], [])


def test_a_pick_is_sent_with_the_question_it_answers():
    asked = comment(
        answer="Which box do you mean?", choices=["Places", "Paths"], picked="The second one"
    )
    earlier = json.dumps(json.loads(sazed().page(asked, drawn()))["earlier"])
    assert "Which box do you mean?" in earlier
    assert "The second one" in earlier


def test_a_finished_answer_is_not_sent_as_an_earlier_question():
    finished = comment(answer="It holds the pins.")
    assert not json.loads(sazed().page(finished, drawn())).get("earlier")


def change(kind, *, box=None, text=None, name=None, inside=None, card=None) -> dict:
    return {"kind": kind, "box": box, "text": text, "name": name, "inside": inside, "card": card}


def rename(box, name):
    return change("rename", box=box, name=name)


def reword(box, text):
    return change("reword", box=box, text=text)


def add_box(name, inside=None, text="Boards at each turn"):
    return change("add_box", name=name, text=text, inside=inside)


def move_box(box, inside):
    return change("move_box", box=box, inside=inside)


def place(card_ref, box):
    return change("place", card=card_ref, box=box)


def file_card(title="The gate opens from both sides", box=None):
    return change("file_card", text=title, box=box)


def reply(*changes, answer="Here is what I did.", ask=None, press=None) -> dict:
    return {"answer": answer, "ask": ask, "changes": list(changes), "press": press}


def planned(*changes, on=None, **said):
    """The plan for these changes; the page it was made from is left as it was."""
    page = on or drawn()
    before = copy.deepcopy(page)
    made = sazed().plan(reply(*changes, **said), page)
    assert page == before
    if made.map is not None:
        project_map.validate(made.map)
    return made


def parts(made) -> dict[str, dict]:
    return {p["id"]: p for p in made.map["parts"]}


def kinds(made) -> list[str]:
    return [c["kind"] for c in made.changes]


@pytest.mark.parametrize(
    ("asked", "field", "before", "after"),
    [
        (rename("place", "Spots"), "name", "Places", "Spots"),
        (reword("place", "Where to go"), "what", "Where things are", "Where to go"),
    ],
    ids=["rename", "reword"],
)
def test_planning_new_words(asked, field, before, after):
    made = planned(asked)
    assert parts(made)["place"][field] == after
    assert made.changes == [
        {"kind": "words", "part": "place", "field": field, "from": before, "to": after}
    ]
    assert (made.answer, made.question, made.refused) == ("Here is what I did.", None, [])


@pytest.mark.parametrize("inside", ["path", None], ids=["inside another", "on its own"])
def test_planning_an_added_box(inside):
    made = planned(add_box("Trail Signs", inside=inside))
    expected = {"id": "trail-signs", "name": "Trail Signs", "what": "Boards at each turn"}
    if inside:
        expected["in"] = inside
    assert parts(made)["trail-signs"] == expected
    assert made.changes == [{"kind": "box", "part": expected}]


@pytest.mark.parametrize(
    ("asked", "expected"),
    [
        (
            move_box("sign", "path"),
            {"part": "sign", "from": None, "at": "left", "to": "path", "toName": "Paths"},
        ),
        (
            move_box("pin", None),
            {"part": "pin", "from": "place", "fromName": "Places", "at": None, "to": None},
        ),
    ],
    ids=["off a side into a box", "out on its own"],
)
def test_planning_a_moved_box(asked, expected):
    made = planned(asked)
    moved = parts(made)[asked["box"]]
    assert moved.get("in") == asked["inside"]
    assert "at" not in moved
    [recorded] = made.changes
    assert recorded["kind"] == "moved"
    assert {k: recorded[k] for k in expected} == expected


def test_planning_a_card_placed_and_one_filed_leaves_the_map_alone():
    made = planned(place("4e5f6a7b", "path"), file_card(box="place"))
    assert (made.map, made.refused, kinds(made)) == (None, [], ["placed", "card"])
    placed, filed = made.changes
    assert (placed["card"], placed["from"], placed["to"], placed["toName"]) == (
        BENCH,
        None,
        "path",
        "Paths",
    )
    assert (filed["card"]["title"], filed["card"]["part"]) == (
        "The gate opens from both sides",
        "place",
    )


def test_a_title_cut_at_a_space_ends_at_the_word_before():
    made = planned(file_card("a" * 199 + " and more"))
    assert made.changes[0]["card"]["title"] == "a" * 199


@pytest.mark.parametrize("named", ["Trail Signs", "trail-signs"], ids=["by name", "by id"])
def test_a_later_change_names_an_added_box(named):
    made = planned(add_box("Trail Signs"), move_box("sign", named), place("4e5f6a7b", named))
    assert made.refused == []
    assert parts(made)["sign"]["in"] == "trail-signs"
    assert made.changes[2]["to"] == "trail-signs"


def test_an_added_box_takes_an_id_nobody_has():
    made = planned(add_box("Path"))
    assert len(parts(made)) == len(MAP["parts"]) + 1
    assert parts(made)["path"] == MAP["parts"][1]


@pytest.mark.parametrize(
    "asked",
    [
        rename("ghost", "Spirits"),
        reword("ghost", "Nothing"),
        add_box("Fords", inside="ghost"),
        move_box("ghost", None),
        move_box("path", "ghost"),
        place("ffffffff", "path"),
        place("4e5f6a7b", "ghost"),
        file_card(box="ghost"),
        file_card(title=""),
        move_box("place", "pin"),
        rename("place", ""),
        reword("place", ""),
    ],
)
def test_a_change_that_cannot_be_made_is_refused(asked):
    made = planned(asked)
    assert (made.map, made.changes) == (None, [])
    assert made.refused


@pytest.mark.parametrize(
    "asked",
    [rename("place", "n" * 41), reword("place", "w" * 81), add_box("n" * 41, text="w" * 81)],
    ids=["a long name", "a long line", "a long new box"],
)
def test_the_planned_map_keeps_to_the_maps_limits(asked):
    planned(asked)


def test_a_fourth_level_of_boxes_is_refused():
    made = planned(add_box("Deep", inside="pin"), add_box("Deeper", inside="Deep"))
    assert made.map is None
    assert made.changes == []
    assert made.refused


def test_the_map_changes_go_together_and_other_changes_do_not_wait_for_them():
    made = planned(rename("place", "Spots"), rename("ghost", "Spirits"), file_card())
    assert (made.map, kinds(made)) == (None, ["card"])
    assert made.refused


@pytest.mark.parametrize(
    "dependent",
    [file_card(box="Trail Signs"), place("4e5f6a7b", "Trail Signs")],
    ids=["a card filed on it", "a card placed on it"],
)
def test_what_leans_on_a_refused_box_is_refused_with_it(dependent):
    made = planned(add_box("Trail Signs", inside="ghost"), dependent)
    assert (made.map, made.changes) == (None, [])


@pytest.mark.parametrize(
    "changes",
    [
        [add_box(f"Extra {n}") for n in range(7)],
        [file_card(f"Bench number {n} is dry") for n in range(7)],
    ],
    ids=["boxes", "cards"],
)
def test_no_more_than_five_changes_are_planned(changes):
    made = planned(*changes)
    assert len(made.changes) <= 5
    assert made.refused
    if made.map is not None:
        assert len(made.map["parts"]) <= len(MAP["parts"]) + 5


@pytest.mark.parametrize("kind", ["approve", "merge", "start", "finish", "close", "delete"])
def test_a_kind_that_is_not_offered_is_never_planned(kind):
    try:
        made = planned(change(kind, card="0a1b2c3d", box="place"))
    except ValueError:
        return
    assert (made.map, made.changes) == (None, [])


@pytest.mark.parametrize(
    ("press", "opens"),
    [("0a1b2c3d", GATE), ("ffffffff", None), (None, None)],
    ids=["a card here", "a card from elsewhere", "none"],
)
def test_only_a_card_of_this_project_is_offered_to_open(press, opens):
    assert planned(press=press).press == opens


def test_a_question_plans_no_change_and_is_cut():
    ask = {"question": "q" * 400, "choices": [letter * 90 for letter in "abcdef"]}
    made = planned(rename("place", "Spots"), file_card(), answer="", ask=ask)
    assert made.question == "q" * 300
    assert made.choices == [letter * 60 for letter in "abcd"]
    assert (made.map, made.changes) == (None, [])


def test_the_answer_is_cut_to_2000_characters():
    assert planned(answer="a" * 2500).answer == "a" * 2000


@pytest.mark.parametrize(
    "said",
    [
        None,
        "Done.",
        [],
        {},
        reply(answer=7),
        reply() | {"changes": "rename"},
        reply() | {"changes": ["rename"]},
        reply() | {"ask": "Which?"},
    ],
    ids=[
        "nothing",
        "text",
        "a list",
        "no fields",
        "a number for an answer",
        "changes not a list",
        "a change not an object",
        "a question not an object",
    ],
)
def test_an_answer_that_is_not_the_schema_is_a_value_error(said):
    with pytest.raises(ValueError):
        sazed().plan(said, drawn())


@pytest_asyncio.fixture
async def wire(monkeypatch):
    """The real Anthropic client over a transport that answers itself; the bodies it was sent."""
    sent: list[dict] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content))
        return httpx2.Response(
            200,
            json={
                "id": "msg_invented",
                "type": "message",
                "role": "assistant",
                "model": settings.sonnet_model,
                "content": [{"type": "text", "text": json.dumps(ANSWER)}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 120, "output_tokens": 30},
            },
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as transport:
        client = anthropic.AsyncAnthropic(api_key="invented", http_client=transport)
        monkeypatch.setattr(agent_client, "_client", client)
        monkeypatch.setattr(settings, "llm_cost_tracking", False)
        yield sent


async def test_one_request_asks_sonnet_for_the_answer_as_json(wire):
    assert await sazed()._ask("the system words", '{"comment": "Why this one?"}') == ANSWER

    [body] = wire
    assert body["model"] == settings.sonnet_model
    assert "the system words" in json.dumps(body["system"])
    [message] = body["messages"]
    assert message["role"] == "user"
    assert "Why this one?" in json.dumps(message["content"])

    asked = body["output_config"]["format"]
    assert asked["type"] == "json_schema"
    fields = asked["schema"]["properties"]
    assert set(fields) == {"answer", "ask", "changes", "press"}
    each = fields["changes"]["items"]["properties"]
    assert set(each) == CHANGE_FIELDS
    assert set(each["kind"]["enum"]) == KINDS


class Runs:
    """Stands in for `answer_next`, counting the calls and finding nothing waiting."""

    def __init__(self) -> None:
        self.count = 0

    async def __call__(self) -> bool:
        self.count += 1
        return False


@pytest_asyncio.fixture
async def runs(monkeypatch):
    runs = Runs()
    monkeypatch.setattr(sazed(), "answer_next", runs)
    monkeypatch.setattr(db, "_pool", NoRows())
    monkeypatch.setattr(settings, "worker_key", "worker-key")
    monkeypatch.setattr(settings, "database_url", "postgresql://unused.test/sazed")
    yield runs
    await sazed().stop()


async def until(reached, seconds: float = 2.0) -> None:
    async with asyncio.timeout(seconds):
        while not reached():
            await asyncio.sleep(0.01)


async def test_being_woken_runs_the_loop_within_two_seconds(runs):
    await sazed().start()
    sazed().answer_soon()
    await until(lambda: runs.count >= 1)
    await asyncio.sleep(0.1)
    seen = runs.count

    sazed().answer_soon()

    await until(lambda: runs.count > seen)


async def test_the_loop_does_not_run_away_from_the_homelab(runs, monkeypatch):
    monkeypatch.setattr(settings, "worker_key", "")
    await sazed().start()
    sazed().answer_soon()
    await asyncio.sleep(0.1)
    assert runs.count == 0


async def test_a_stopped_loop_stays_stopped(runs):
    await sazed().start()
    sazed().answer_soon()
    await until(lambda: runs.count >= 1)
    await sazed().stop()
    seen = runs.count

    sazed().answer_soon()
    await asyncio.sleep(0.1)

    assert runs.count == seen
    await sazed().stop()


async def test_nothing_waiting_is_said_so_without_a_model_call(monkeypatch):
    ask = AsyncMock()
    monkeypatch.setattr(sazed(), "_ask", ask)
    monkeypatch.setattr(db, "_pool", NoRows())
    monkeypatch.setattr(settings, "worker_key", "")
    assert await sazed().answer_next() is False
    ask.assert_not_awaited()


async def test_the_app_starts_and_stops_it(monkeypatch):
    for value in list(vars(main).values()):
        if inspect.ismodule(value):
            for hook in ("start", "stop"):
                if inspect.iscoroutinefunction(getattr(value, hook, None)):
                    monkeypatch.setattr(value, hook, AsyncMock())
    for name in ("init_pool", "close_pool", "http_client_startup", "http_client_shutdown"):
        monkeypatch.setattr(main, name, AsyncMock())
    for name in ("_configure_logging", "_configure_sentry"):
        monkeypatch.setattr(main, name, MagicMock())
    start, stop = AsyncMock(), AsyncMock()
    monkeypatch.setattr(sazed(), "start", start)
    monkeypatch.setattr(sazed(), "stop", stop)

    async with main.lifespan(main.app):
        start.assert_awaited_once()
        stop.assert_not_awaited()

    stop.assert_awaited_once()


@pytest_asyncio.fixture
async def api(monkeypatch):
    """The real app, keyed, over an empty database."""
    monkeypatch.setattr(settings, "api_key", KEY)
    monkeypatch.setattr(db, "_pool", NoRows())
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", headers={"X-API-Key": KEY}
    ) as client:
        yield client


@pytest.mark.parametrize("key", ["", "wrong"])
async def test_the_undo_route_takes_the_key(api, key):
    assert (await api.post(UNDO, headers={"X-API-Key": key})).status_code == 401


async def test_the_undo_route_404s_an_unknown_comment(api):
    response = await api.post(UNDO)
    assert response.status_code == 404, response.text
    assert response.json()["detail"] != "Not Found"


@pytest.mark.parametrize(
    ("links", "box", "into", "kept", "dropped"),
    [
        (["place > path", "path > sign"], "path", "place", ["path > sign"], ["place > path"]),
        (["path > place"], "path", "place", [], ["path > place"]),
        (["place > path", "sign > pin"], "path", "pin", ["sign > pin"], ["place > path"]),
    ],
    ids=["into its arrows end", "the other way round", "two levels down"],
)
def test_a_move_drops_only_the_arrows_to_what_now_holds_it(links, box, into, kept, dropped):
    made = planned(move_box(box, into), on=drawn(MAP | {"links": links}))
    assert made.map["links"] == kept
    [moved] = made.changes
    assert moved["links"] == dropped


def test_a_move_that_drops_no_arrow_records_none():
    [moved] = planned(move_box("sign", "path")).changes
    assert "links" not in moved
