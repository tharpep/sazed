"""Sazed answering comments on Postgres, the model replaced. Runs where TEST_DATABASE_URL is set.

Interface under test: `comment_answers.answer_next()`, `undo(comment_id)`, `start()`, `stop()` and
`_ask(system, user)`, the only call that reaches the model.
"""

import asyncio
import copy
import importlib
import json
import uuid
from datetime import UTC, datetime, timedelta

import anthropic
import httpx
import pytest
import pytest_asyncio

from app.board import comments, project_map, projects
from app.config import settings
from app.main import app

SLUG = "trail-map"
OTHER = "river-map"
ON = {"kind": "part", "id": "place", "name": "Places"}
MAP = {
    "parts": [
        {"id": "place", "name": "Places", "what": "Where things are", "now": ["Shows a pin"]},
        {"id": "path", "name": "Paths", "what": "How you get there"},
        {"id": "pin", "name": "Pins", "what": "Marks on the map", "in": "place"},
        {"id": "sign", "name": "Signs", "what": "Words by the way", "at": "left"},
    ],
    "links": ["place > path"],
}
OTHER_MAP = {"parts": [{"id": "river", "name": "Rivers", "what": "Where water is"}], "links": []}
FAILED_ANSWER = "I couldn't answer this. Try again."
SAID = "Here is what I did."
_REQUEST = httpx.Request("POST", "https://api.anthropic.com/v1/messages")

_CLEAR = (
    "DELETE FROM card_events",
    "DELETE FROM agent_session_events",
    "DELETE FROM agent_sessions",
    "DELETE FROM pr_snapshots",
    "DELETE FROM backlog_items",
    "DELETE FROM jobs",
    "DELETE FROM plans",
    "DELETE FROM projects",
)


def sazed():
    """The module under test, imported at the call so that its absence fails tests one by one."""
    return importlib.import_module("app.board.comment_answers")


def change(kind, *, box=None, text=None, name=None, inside=None, card=None) -> dict:
    return {
        "kind": kind,
        "box": box,
        "text": text,
        "name": name,
        "inside": inside,
        "card": card,
    }


def rename(box, name):
    return change("rename", box=box, name=name)


def reword(box, text):
    return change("reword", box=box, text=text)


def add_box(name, inside=None, text="Boards at each turn"):
    return change("add_box", name=name, text=text, inside=inside)


def move_box(box, inside):
    return change("move_box", box=box, inside=inside)


def place(card, box):
    return change("place", card=card, box=box)


def file_card(title="The gate opens from both sides", box=None):
    return change("file_card", text=title, box=box)


def reply(*changes, answer=SAID, ask=None, press=None) -> dict:
    return {"answer": answer, "ask": ask, "changes": list(changes), "press": press}


class Model:
    """Stands in for `_ask`: keeps what it was sent and answers as told."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.reply: object = reply()
        self.error: Exception | None = None
        self.meanwhile = None

    async def __call__(self, system: str, user: str) -> dict:
        self.calls.append((system, json.loads(user)))
        await asyncio.sleep(0)
        if self.meanwhile:
            meanwhile, self.meanwhile = self.meanwhile, None
            await meanwhile()
        if self.error:
            raise self.error
        return copy.deepcopy(self.reply)


@pytest.fixture
def model(monkeypatch) -> Model:
    model = Model()
    monkeypatch.setattr(sazed(), "_ask", model)
    monkeypatch.setattr(settings, "worker_key", "")
    return model


@pytest.fixture
async def db(pool):
    for statement in _CLEAR:
        await pool.execute(statement)
    return pool


async def card(db, title="Oil the gate", **cols) -> str:
    """A card on the board; its id as `item:<uuid>`."""
    base = {
        "type": "planned",
        "status": "new",
        "title": title,
        "fingerprint": title.lower(),
        "source": "console",
    } | cols
    marks = ", ".join(f"${i}" for i in range(1, len(base) + 1))
    found = await db.fetchval(
        f"INSERT INTO backlog_items ({', '.join(base)}) VALUES ({marks}) RETURNING id",
        *base.values(),
    )
    return f"item:{found}"


def short(card_id: str) -> str:
    """The 8 characters a card is named by to the model."""
    return card_id.removeprefix("item:")[:8]


def item(card_id: str) -> uuid.UUID:
    return uuid.UUID(card_id.removeprefix("item:"))


async def card_row(db, card_id: str) -> dict:
    return dict(await db.fetchrow("SELECT * FROM backlog_items WHERE id = $1", item(card_id)))


async def project(slug: str, the_map: dict | None) -> str:
    await projects.create_project(slug=slug, title=slug.replace("-", " ").title())
    step = await projects.create_workstream(slug, title="A first walk")
    if the_map:
        await projects.save_map(slug, the_map, 0)
    return step["id"]


@pytest.fixture
async def world(db) -> dict[str, str]:
    """Two mapped projects with a step each and a card each."""
    step = await project(SLUG, MAP)
    other_step = await project(OTHER, OTHER_MAP)
    return {
        "step": step,
        "card": await card(db, workstream_id=uuid.UUID(step)),
        "other card": await card(
            db, "Dredge the channel", workstream_id=uuid.UUID(other_step), part="river"
        ),
    }


async def the_map(db, slug: str = SLUG) -> dict | None:
    raw = await db.fetchval("SELECT map FROM projects WHERE slug = $1", slug)
    return json.loads(raw) if raw else None


async def version(db, slug: str = SLUG) -> int:
    return await db.fetchval("SELECT map_version FROM projects WHERE slug = $1", slug)


async def boxes(db, slug: str = SLUG) -> dict[str, dict]:
    return {p["id"]: p for p in (await the_map(db, slug))["parts"]}


async def filed(db, world) -> list[dict]:
    """Cards that were not there when the world was made."""
    known = [item(world["card"]), item(world["other card"])]
    rows = await db.fetch("SELECT * FROM backlog_items WHERE id <> ALL($1::uuid[])", known)
    return [dict(r) for r in rows]


async def board(db) -> dict:
    """Everything an answer or an undo may write, the comments aside."""
    maps = await db.fetch("SELECT slug, map, map_version FROM projects ORDER BY slug")
    cards = await db.fetch("SELECT * FROM backlog_items ORDER BY id")
    return {
        "maps": [dict(r) for r in maps],
        "cards": [dict(r) for r in cards],
        "events": await db.fetchval("SELECT count(*) FROM card_events"),
        "jobs": await db.fetchval("SELECT count(*) FROM jobs"),
    }


async def post(text: str = "Please fix this.", reader: str = "sazed", slug: str = SLUG) -> str:
    return (await comments.post(slug, on=ON, text=text, reader=reader))["id"]


async def row(db, comment_id: str) -> dict:
    found = await db.fetchrow("SELECT * FROM project_comments WHERE id = $1", uuid.UUID(comment_id))
    return dict(found)


async def set_row(db, comment_id: str, **cols) -> None:
    sets = ", ".join(f"{name} = ${i}" for i, name in enumerate(cols, start=2))
    await db.execute(
        f"UPDATE project_comments SET {sets} WHERE id = $1", uuid.UUID(comment_id), *cols.values()
    )


async def view(comment_id: str, slug: str = SLUG) -> dict:
    return next(c for c in await comments.list_comments(slug) if c["id"] == comment_id)


async def answer_next() -> bool:
    async with asyncio.timeout(10):
        return await sazed().answer_next()


async def answered(model: Model, *changes, **said) -> dict:
    """A comment the model answered with these changes; its view afterwards."""
    model.reply = reply(*changes, **said)
    comment_id = await post()
    assert await answer_next() is True
    return await view(comment_id)


async def undo(comment_id: str) -> dict:
    async with asyncio.timeout(10):
        return await sazed().undo(uuid.UUID(comment_id))


def assert_nothing_done(found: dict) -> None:
    assert (found["state"], found["changes"]) == ("failed", [])


@pytest.mark.parametrize(
    "asked",
    [
        lambda w: rename("river", "Streams"),
        lambda w: reword("river", "Where streams are"),
        lambda w: move_box("river", None),
        lambda w: move_box("river", "place"),
        lambda w: move_box("path", "river"),
        lambda w: add_box("Fords", inside="river"),
        lambda w: place(short(w["card"]), "river"),
        lambda w: file_card(box="river"),
        lambda w: place(short(w["other card"]), "path"),
        lambda w: rename("ghost", "Spirits"),
        lambda w: place("ffffffff", "path"),
    ],
    ids=[
        "rename their box",
        "reword their box",
        "move their box",
        "move their box in here",
        "move a box into theirs",
        "add a box inside theirs",
        "place a card on their box",
        "file a card on their box",
        "place their card",
        "a box nobody has",
        "a card nobody has",
    ],
)
async def test_nothing_outside_the_comments_project_can_be_touched(db, world, model, asked):
    before = await board(db)
    found = await answered(model, asked(world))
    assert_nothing_done(found)
    assert await board(db) == before


async def test_a_card_of_another_project_cannot_be_offered_to_open(db, world, model):
    found = await answered(model, press=short(world["other card"]))
    assert found["press"] is None


@pytest.mark.parametrize(
    "words",
    ["Approve it.", "Merge it.", "Start it.", "Finish it.", "Close it."],
)
async def test_a_comment_asking_to_decide_a_card_only_points_at_it(db, world, model, words):
    before = await board(db)
    model.reply = reply(answer="A comment can't do that.", press=short(world["card"]))
    comment_id = await post(words)
    assert await answer_next() is True
    found = await view(comment_id)
    assert (found["state"], found["answer"]) == ("done", "A comment can't do that.")
    assert (found["press"], found["changes"], found["closed"]) == (world["card"], [], False)
    assert await board(db) == before


@pytest.mark.parametrize("kind", ["approve", "merge", "start", "finish", "close", "delete"])
async def test_a_change_of_a_kind_that_is_not_offered_does_nothing(db, world, model, kind):
    before = await board(db)
    found = await answered(model, change(kind, card=short(world["card"]), box="place"))
    assert found["state"] in ("done", "failed")
    assert (found["changes"], found["closed"]) == ([], False)
    assert await board(db) == before


async def test_placing_a_card_changes_its_box_and_nothing_that_decides_it(db, world, model):
    before = await card_row(db, world["card"])
    await answered(model, place(short(world["card"]), "path"))
    after = await card_row(db, world["card"])
    assert after["part"] == "path"
    assert {k: v for k, v in after.items() if k not in ("part", "updated_at")} == {
        k: v for k, v in before.items() if k not in ("part", "updated_at")
    }
    assert await db.fetchval("SELECT count(*) FROM jobs") == 0


async def test_a_filed_card_is_neither_ranked_approved_nor_started(db, world, model):
    await answered(model, file_card(box="place"))
    [new] = await filed(db, world)
    assert new["status"] == "new"
    for column in ("rank", "plan_approved_at", "started_at", "job_id", "decided_at"):
        assert new[column] is None, column
    assert await db.fetchval("SELECT count(*) FROM jobs") == 0


async def test_at_most_five_boxes_are_added_by_one_answer(db, world, model):
    found = await answered(model, *[add_box(f"Extra {n}") for n in range(7)])
    added = set(await boxes(db)) - {p["id"] for p in MAP["parts"]}
    assert len(added) <= 5
    assert len(found["changes"]) == len(added)
    assert found["state"] in ("done", "failed")
    assert found["answer"] != SAID


async def test_at_most_five_cards_are_filed_by_one_answer(db, world, model):
    titles = [
        "The gate opens both ways",
        "Benches are dry after rain",
        "Maps print on one sheet",
        "Dogs have water at the top",
        "Lamps come on at dusk",
        "Bikes can be locked up",
        "Steps are marked in white",
    ]
    found = await answered(model, *[file_card(title) for title in titles])
    new = await filed(db, world)
    assert len(new) <= 5
    assert len(found["changes"]) == len(new)
    assert found["answer"] != SAID


@pytest.mark.parametrize(
    "asked",
    [
        [move_box("place", "pin")],
        [move_box("place", "place")],
        [add_box("Deep", inside="pin"), add_box("Deeper", inside="Deep")],
        [rename("place", "")],
        [reword("place", "")],
    ],
    ids=[
        "inside its own child",
        "inside itself",
        "four levels",
        "no name",
        "no line",
    ],
)
async def test_an_invalid_map_is_never_saved(db, world, model, asked):
    before = await board(db)
    found = await answered(model, *asked)
    assert_nothing_done(found)
    assert await board(db) == before


@pytest.mark.parametrize(
    "asked",
    [rename("place", "n" * 41), reword("place", "w" * 81), add_box("n" * 41, text="w" * 81)],
    ids=["a long name", "a long line", "a long new box"],
)
async def test_words_over_the_maps_limits_never_reach_it(db, world, model, asked):
    await answered(model, asked)
    project_map.validate(await the_map(db))


async def test_a_full_map_takes_no_further_box(db, world, model):
    parts = [{"id": f"b{n}", "name": f"Box {n}", "what": "A box"} for n in range(40)]
    await projects.save_map(SLUG, {"parts": parts, "links": []}, 1)
    before = await board(db)
    assert_nothing_done(await answered(model, add_box("One more")))
    assert await board(db) == before


async def test_a_project_without_a_map_has_no_box_to_rename(db, model):
    await project(SLUG, None)
    assert_nothing_done(await answered(model, rename("place", "Spots")))
    assert await the_map(db) is None


async def test_the_maps_changes_are_made_together_or_not_at_all(db, world, model):
    before = await board(db)
    found = await answered(model, rename("place", "Spots"), rename("ghost", "Spirits"))
    assert_nothing_done(found)
    assert await board(db) == before


async def test_what_does_not_depend_on_a_refused_change_is_done_and_the_rest_is_named(
    db, world, model
):
    before = await the_map(db)
    found = await answered(model, rename("place", "Spots"), rename("ghost", "Spirits"), file_card())
    assert await the_map(db) == before
    assert [c["kind"] for c in found["changes"]] == ["card"]
    assert len(await filed(db, world)) == 1
    assert found["state"] == "done"
    assert found["answer"].startswith(SAID) and len(found["answer"]) > len(SAID)


@pytest.mark.parametrize(
    "dependent",
    [
        lambda w: file_card(box="Trail Signs"),
        lambda w: place(short(w["card"]), "Trail Signs"),
    ],
    ids=["a card filed on it", "a card placed on it"],
)
async def test_what_depends_on_a_box_that_was_not_added_is_not_done(db, world, model, dependent):
    before = await board(db)
    found = await answered(model, add_box("Trail Signs", inside="ghost"), dependent(world))
    assert_nothing_done(found)
    assert await board(db) == before


def _closes(db, comment_id):
    return comments.change(uuid.UUID(comment_id), closed=True)


def _hands_over(db, comment_id):
    return set_row(db, comment_id, reader="claude", state="kept", updated_at=datetime.now(UTC))


def _rewrites(db, comment_id):
    return set_row(db, comment_id, text="Never mind.", updated_at=datetime.now(UTC))


@pytest.mark.parametrize("his", [_closes, _hands_over, _rewrites])
@pytest.mark.parametrize("ending", ["changes", "a question", "a model error"])
async def test_what_pryce_does_while_sazed_works_wins(db, world, model, his, ending):
    comment_id = await post()
    before = await board(db)
    left: dict = {}

    async def meanwhile():
        await his(db, comment_id)
        left.update(await row(db, comment_id))

    model.meanwhile = meanwhile
    model.reply = reply(rename("place", "Spots"), file_card(), press=short(world["card"]))
    if ending == "a question":
        model.reply = reply(answer="", ask={"question": "Which?", "choices": ["One", "Two"]})
    if ending == "a model error":
        model.error = anthropic.APIConnectionError(request=_REQUEST)
    await answer_next()

    assert left
    assert await row(db, comment_id) == left
    assert await board(db) == before


@pytest_asyncio.fixture
async def unrecordable(db):
    """No comment can be saved holding changes."""
    await db.execute(
        "CREATE OR REPLACE FUNCTION refuse_changes() RETURNS trigger LANGUAGE plpgsql AS"
        " $$ BEGIN RAISE EXCEPTION 'invented save failure'; END $$"
    )
    await db.execute(
        "CREATE TRIGGER refuse_changes BEFORE UPDATE ON project_comments FOR EACH ROW"
        " WHEN (NEW.changes <> '[]'::jsonb) EXECUTE FUNCTION refuse_changes()"
    )
    yield
    await db.execute("DROP TRIGGER IF EXISTS refuse_changes ON project_comments")
    await db.execute("DROP FUNCTION refuse_changes()")


@pytest.mark.parametrize(
    "asked",
    [
        lambda w: rename("place", "Spots"),
        lambda w: place(short(w["card"]), "path"),
        lambda w: file_card(),
    ],
    ids=["the map", "a placed card", "a filed card"],
)
async def test_a_change_that_cannot_be_recorded_is_not_made(db, world, model, unrecordable, asked):
    before = await board(db)
    model.reply = reply(asked(world))
    comment_id = await post()
    try:
        await answer_next()
    except Exception as exc:
        assert "invented save failure" in str(exc)
    assert await board(db) == before
    assert (await view(comment_id))["state"] != "done"


async def test_an_edit_to_the_map_made_meanwhile_is_kept(db, world, model):
    async def meanwhile():
        edited = copy.deepcopy(MAP)
        edited["parts"][1]["name"] = "Ways"
        await projects.save_map(SLUG, edited, 1)

    model.meanwhile = meanwhile
    found = await answered(model, rename("place", "Spots"))
    now = await boxes(db)
    assert (now["place"]["name"], now["path"]["name"]) == ("Spots", "Ways")
    assert (found["state"], await version(db)) == ("done", 3)


async def test_a_box_removed_meanwhile_is_not_brought_back(db, world, model):
    async def meanwhile():
        parts = [p for p in MAP["parts"] if p["id"] != "pin"]
        await projects.save_map(SLUG, MAP | {"parts": parts}, 1)

    model.meanwhile = meanwhile
    found = await answered(model, rename("pin", "Flags"))
    assert_nothing_done(found)
    assert "pin" not in await boxes(db)


@pytest.mark.parametrize(
    ("asked", "field", "before", "after"),
    [
        (rename("place", "Spots"), "name", "Places", "Spots"),
        (reword("place", "Where to go"), "what", "Where things are", "Where to go"),
    ],
    ids=["rename", "reword"],
)
async def test_new_words_are_saved_and_recorded(db, world, model, asked, field, before, after):
    found = await answered(model, asked)
    assert (await boxes(db))["place"][field] == after
    assert found["changes"] == [
        {"kind": "words", "part": "place", "field": field, "from": before, "to": after}
    ]
    assert (found["state"], found["answer"], found["undone"]) == ("done", SAID, False)
    assert await version(db) == 2


@pytest.mark.parametrize("inside", ["path", None], ids=["inside another", "on its own"])
async def test_an_added_box_is_saved_and_recorded(db, world, model, inside):
    found = await answered(model, add_box("Trail Signs", inside=inside))
    now = await boxes(db)
    [new] = [now[i] for i in set(now) - {p["id"] for p in MAP["parts"]}]
    expected = {"id": "trail-signs", "name": "Trail Signs", "what": "Boards at each turn"}
    if inside:
        expected["in"] = inside
    assert new == expected
    assert found["changes"] == [{"kind": "box", "part": expected}]
    project_map.validate(await the_map(db))


@pytest.mark.parametrize("named", ["Trail Signs", "trail-signs"], ids=["by name", "by id"])
async def test_a_later_change_can_name_the_box_an_earlier_one_added(db, world, model, named):
    found = await answered(
        model,
        add_box("Trail Signs"),
        move_box("sign", named),
        place(short(world["card"]), named),
        file_card(box=named),
    )
    assert (await boxes(db))["sign"]["in"] == "trail-signs"
    assert (await card_row(db, world["card"]))["part"] == "trail-signs"
    [new] = await filed(db, world)
    assert new["part"] == "trail-signs"
    assert [c["kind"] for c in found["changes"]] == ["box", "moved", "placed", "card"]


async def test_an_added_box_never_takes_an_id_in_use(db, world, model):
    await answered(model, add_box("Path"))
    now = await boxes(db)
    assert len(now) == len(MAP["parts"]) + 1
    assert now["path"] == MAP["parts"][1]
    project_map.validate(await the_map(db))


async def test_a_box_moved_into_another_is_recorded_with_where_it_stood(db, world, model):
    found = await answered(model, move_box("sign", "path"))
    sign = (await boxes(db))["sign"]
    assert sign["in"] == "path" and "at" not in sign
    [moved] = found["changes"]
    assert {k: moved[k] for k in ("kind", "part", "name", "from", "at", "to", "toName")} == {
        "kind": "moved",
        "part": "sign",
        "name": "Signs",
        "from": None,
        "at": "left",
        "to": "path",
        "toName": "Paths",
    }


async def test_a_box_moved_onto_its_own_is_recorded_with_what_held_it(db, world, model):
    found = await answered(model, move_box("pin", None))
    assert "in" not in (await boxes(db))["pin"]
    [moved] = found["changes"]
    assert {k: moved[k] for k in ("kind", "part", "from", "fromName", "at", "to")} == {
        "kind": "moved",
        "part": "pin",
        "from": "place",
        "fromName": "Places",
        "at": None,
        "to": None,
    }


@pytest.mark.parametrize("was_on", [None, "place"], ids=["from no box", "from a box"])
async def test_a_placed_card_is_recorded_with_its_old_box(db, world, model, was_on):
    await db.execute(
        "UPDATE backlog_items SET part = $2 WHERE id = $1", item(world["card"]), was_on
    )
    found = await answered(model, place(short(world["card"]), "path"))
    assert (await card_row(db, world["card"]))["part"] == "path"
    assert found["changes"] == [
        {
            "kind": "placed",
            "card": world["card"],
            "title": "Oil the gate",
            "from": was_on,
            "to": "path",
            "toName": "Paths",
        }
    ]
    assert await version(db) == 1


@pytest.mark.parametrize("box", ["place", None], ids=["on a box", "on no box"])
async def test_a_filed_card_goes_under_the_current_step_and_is_recorded(db, world, model, box):
    await projects.update_workstream(uuid.UUID(world["step"]), state="done")
    current = await projects.create_workstream(SLUG, title="A second walk")
    found = await answered(model, file_card("The gate opens from both sides", box=box))
    [new] = await filed(db, world)
    assert (new["title"], new["part"]) == ("The gate opens from both sides", box)
    assert str(new["workstream_id"]) == current["id"]
    assert new["source"] != "console"
    assert found["changes"] == [
        {
            "kind": "card",
            "card": {
                "id": f"item:{new['id']}",
                "title": "The gate opens from both sides",
                "part": box,
            },
        }
    ]


async def test_one_answers_map_changes_make_one_new_version(db, world, model):
    found = await answered(model, rename("place", "Spots"), reword("path", "Ways through"))
    assert [c["field"] for c in found["changes"]] == ["name", "what"]
    assert await version(db) == 2


async def test_an_answer_without_changes_is_done_and_writes_only_the_comment(db, world, model):
    before = await board(db)
    found = await answered(model, answer="It holds the pins.")
    assert (found["state"], found["answer"], found["changes"]) == (
        "done",
        "It holds the pins.",
        [],
    )
    assert (found["press"], found["by"], found["choices"] or []) == (None, None, [])
    assert await board(db) == before


def parts_and_links(stored: dict) -> tuple:
    return {p["id"]: p for p in stored["parts"]}, stored["links"]


async def what_stands(db, world) -> tuple:
    """The map's boxes and links, and where the world's card sits."""
    return (
        parts_and_links(await the_map(db)),
        (await card_row(db, world["card"]))["part"],
    )


@pytest.mark.parametrize(
    "asked",
    [
        lambda w: [rename("place", "Spots")],
        lambda w: [reword("place", "Where to go")],
        lambda w: [add_box("Trail Signs", inside="path")],
        lambda w: [move_box("sign", "path")],
        lambda w: [move_box("pin", None)],
        lambda w: [move_box("pin", "path")],
        lambda w: [place(short(w["card"]), "path")],
        lambda w: [rename("place", "Spots"), rename("place", "Areas")],
        lambda w: [
            add_box("Trail Signs"),
            move_box("sign", "Trail Signs"),
            place(short(w["card"]), "Trail Signs"),
            rename("place", "Spots"),
            add_box("Posts", inside="Trail Signs"),
        ],
    ],
    ids=[
        "rename",
        "reword",
        "added box",
        "moved off a side",
        "moved out",
        "moved between",
        "placed card",
        "renamed twice",
        "five that lean on each other",
    ],
)
async def test_undo_puts_back_what_the_answer_changed(db, world, model, asked):
    before = await what_stands(db, world)
    changes = asked(world)
    made = await answered(model, *changes)
    assert len(made["changes"]) == len(changes)

    undone = await undo(made["id"])
    assert undone["undone"] is True
    assert undone["by"] is None
    assert undone == await view(made["id"])
    assert await what_stands(db, world) == before
    project_map.validate(await the_map(db))


async def test_undoing_a_filed_card_dismisses_it_with_a_note(db, world, model):
    made = await answered(model, file_card(box="place"))
    assert (await undo(made["id"]))["undone"] is True
    [new] = await filed(db, world)
    assert new["status"] == "dismissed"
    assert new["note"]


async def test_undo_leaves_later_edits_to_other_things(db, world, model):
    made = await answered(model, rename("place", "Spots"))
    edited = await the_map(db)
    edited["parts"][1]["name"] = "Ways"
    await projects.save_map(SLUG, edited, await version(db))
    await undo(made["id"])
    now = await boxes(db)
    assert (now["place"]["name"], now["path"]["name"]) == ("Places", "Ways")


async def asked_again(model: Model, comment_id: str, *changes, **said) -> dict:
    """The same comment sent back to Sazed and answered with these changes."""
    await comments.change(uuid.UUID(comment_id), reader="sazed")
    model.reply = reply(*changes, **said)
    assert await answer_next() is True
    return await view(comment_id)


async def test_a_second_answer_adds_its_changes_after_the_earlier_ones(db, world, model):
    before = await what_stands(db, world)
    first = await answered(model, rename("place", "Spots"))
    second = await asked_again(
        model,
        first["id"],
        rename("place", "Areas"),
        place(short(world["card"]), "path"),
        file_card(),
    )
    assert second["changes"][:1] == first["changes"]
    assert [c["kind"] for c in second["changes"]] == ["words", "words", "placed", "card"]
    assert second["changes"][1]["from"] == "Spots"

    await undo(first["id"])
    assert await what_stands(db, world) == before
    [new] = await filed(db, world)
    assert new["status"] == "dismissed"


@pytest.mark.parametrize("ending", ["an answer", "a question", "a model error"])
async def test_a_second_answer_without_changes_keeps_the_earlier_ones(db, world, model, ending):
    first = await answered(model, rename("place", "Spots"))
    said = {}
    if ending == "a question":
        said = {"answer": "", "ask": {"question": "Which?", "choices": ["One", "Two"]}}
    if ending == "a model error":
        model.error = TimeoutError()
    second = await asked_again(model, first["id"], **said)
    assert second["changes"] == first["changes"]

    await undo(first["id"])
    assert (await boxes(db))["place"]["name"] == "Places"


async def test_undo_across_two_answers_is_refused_whole(db, world, model):
    first = await answered(model, rename("place", "Spots"))
    await asked_again(model, first["id"], reword("path", "Ways through"))
    await set_box("place", name="Areas")(db, world)
    await assert_undo_refused(db, first["id"])


async def test_undone_changes_are_dropped_and_the_new_ones_can_be_undone(db, world, model):
    before = await what_stands(db, world)
    first = await answered(model, rename("place", "Spots"))
    await undo(first["id"])

    second = await asked_again(model, first["id"], reword("path", "Ways through"))
    assert [(c["part"], c["field"]) for c in second["changes"]] == [("path", "what")]
    assert second["undone"] is False

    assert (await undo(first["id"]))["undone"] is True
    assert await what_stands(db, world) == before


async def test_undone_changes_stay_gone_after_an_answer_without_changes(db, world, model):
    first = await answered(model, rename("place", "Spots"))
    await undo(first["id"])
    second = await asked_again(model, first["id"])
    assert second["changes"] == []
    await assert_undo_refused(db, first["id"])


async def edit_map(db, edit) -> None:
    stored = await the_map(db)
    edit({p["id"]: p for p in stored["parts"]}, stored)
    await projects.save_map(SLUG, stored, await version(db))


def set_box(box: str, **fields):
    async def later(db, world):
        await edit_map(db, lambda parts, _: parts[box].update(fields))

    return later


def set_card(**cols):
    async def later(db, world):
        sets = ", ".join(f"{name} = ${i}" for i, name in enumerate(cols, start=2))
        await db.execute(
            f"UPDATE backlog_items SET {sets} WHERE id = $1", item(world["card"]), *cols.values()
        )

    return later


def set_filed(**cols):
    async def later(db, world):
        [new] = await filed(db, world)
        sets = ", ".join(f"{name} = ${i}" for i, name in enumerate(cols, start=2))
        await db.execute(
            f"UPDATE backlog_items SET {sets} WHERE id = $1", new["id"], *cols.values()
        )

    return later


async def card_placed_on_the_new_box(db, world) -> None:
    await db.execute(
        "UPDATE backlog_items SET part = 'trail-signs' WHERE id = $1", item(world["card"])
    )


async def box_put_inside_the_new_box(db, world) -> None:
    await edit_map(db, lambda parts, _: parts["pin"].update({"in": "trail-signs"}))


REFUSALS = {
    "renamed since": ([rename("place", "Spots")], set_box("place", name="Areas")),
    "reworded since": ([reword("place", "Where to go")], set_box("place", what="Somewhere")),
    "moved since": ([move_box("pin", "path")], set_box("pin", **{"in": "sign"})),
    "a card on the new box": ([add_box("Trail Signs")], card_placed_on_the_new_box),
    "a box in the new box": ([add_box("Trail Signs")], box_put_inside_the_new_box),
    "placed elsewhere since": ("place", set_card(part="place")),
    "filed card started": (
        [file_card()],
        set_filed(started_at=datetime(2026, 1, 2, tzinfo=UTC), started_by="pryce"),
    ),
    "filed card finished": ([file_card()], set_filed(status="done")),
    "one of two was touched": (
        [file_card(), rename("place", "Spots")],
        set_box("place", name="Areas"),
    ),
    "the other of two was touched": (
        [rename("place", "Spots"), file_card()],
        set_filed(started_at=datetime(2026, 1, 2, tzinfo=UTC), started_by="pryce"),
    ),
}


async def assert_undo_refused(db, comment_id: str, status: int = 409) -> None:
    """A plain reason, and nothing written."""
    before = await board(db), await row(db, comment_id)
    with pytest.raises(comments.CommentError) as caught:
        await undo(comment_id)
    assert caught.value.status == status
    assert str(caught.value)
    assert (await board(db), await row(db, comment_id)) == before


@pytest.mark.parametrize("case", list(REFUSALS))
async def test_undo_is_refused_when_a_later_edit_touched_the_same_thing(db, world, model, case):
    changes, later = REFUSALS[case]
    if changes == "place":
        changes = [place(short(world["card"]), "path")]
    made = await answered(model, *changes)
    assert len(made["changes"]) == len(changes)
    await later(db, world)
    await assert_undo_refused(db, made["id"])


async def test_an_answer_is_undone_once(db, world, model):
    made = await answered(model, rename("place", "Spots"))
    await undo(made["id"])
    await assert_undo_refused(db, made["id"])


@pytest.mark.parametrize(
    "cols",
    [
        {"state": "done"},
        {"state": "failed"},
        {"state": "sent"},
        {"state": "done", "reader": "claude"},
    ],
    ids=["done", "failed", "unread", "claude's"],
)
async def test_a_comment_that_changed_nothing_has_nothing_to_undo(db, world, model, cols):
    comment_id = await post()
    await set_row(db, comment_id, **cols)
    await assert_undo_refused(db, comment_id)


async def test_undoing_an_unknown_comment_is_404(db, model):
    with pytest.raises(comments.CommentError) as caught:
        await sazed().undo(uuid.uuid4())
    assert caught.value.status == 404


async def test_the_undo_route_answers_the_view_then_409_with_a_reason(
    db, world, model, monkeypatch
):
    monkeypatch.setattr(settings, "api_key", "")
    made = await answered(model, rename("place", "Spots"))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        first = await client.post(f"/board/comments/{made['id']}/undo")
        again = await client.post(f"/board/comments/{made['id']}/undo")
    assert first.status_code == 200, first.text
    assert (first.json()["id"], first.json()["undone"]) == (made["id"], True)
    assert again.status_code == 409, again.text
    assert again.json()["detail"]
    assert (await boxes(db))["place"]["name"] == "Places"


@pytest_asyncio.fixture
async def states(db):
    """Every state a comment passes through, in order."""
    await db.execute("CREATE TABLE comment_state_log (n BIGSERIAL, state TEXT)")
    await db.execute(
        "CREATE OR REPLACE FUNCTION log_comment_state() RETURNS trigger LANGUAGE plpgsql AS"
        " $$ BEGIN INSERT INTO comment_state_log (state) VALUES (NEW.state); RETURN NEW; END $$"
    )
    await db.execute(
        "CREATE TRIGGER log_comment_state AFTER UPDATE ON project_comments FOR EACH ROW"
        " WHEN (OLD.state IS DISTINCT FROM NEW.state) EXECUTE FUNCTION log_comment_state()"
    )

    async def seen() -> list[str]:
        rows = await db.fetch("SELECT state FROM comment_state_log ORDER BY n")
        return [r["state"] for r in rows]

    yield seen
    await db.execute("DROP TRIGGER IF EXISTS log_comment_state ON project_comments")
    await db.execute("DROP FUNCTION log_comment_state()")
    await db.execute("DROP TABLE comment_state_log")


@pytest.mark.parametrize("ends", ["done", "asks", "failed"])
async def test_a_comment_is_read_then_worked_on_then_ended(db, world, model, states, ends):
    if ends == "asks":
        model.reply = reply(answer="", ask={"question": "Which?", "choices": ["One", "Two"]})
    if ends == "failed":
        model.error = TimeoutError()
    await post()
    assert await answer_next() is True
    assert await states() == ["reading", "working", ends]


async def test_the_model_is_called_while_the_comment_is_working(db, world, model):
    comment_id = await post()
    seen: dict = {}

    async def meanwhile():
        found = await row(db, comment_id)
        seen.update(state=found["state"], by=found["taken_by"], shown=await view(comment_id))

    model.meanwhile = meanwhile
    await answer_next()
    assert (seen["state"], seen["by"]) == ("working", "sazed")
    assert seen["shown"]["by"] is None


async def test_a_question_changes_nothing_whatever_else_the_model_said(db, world, model):
    before = await board(db)
    found = await answered(
        model,
        rename("place", "Spots"),
        file_card(),
        answer="",
        ask={"question": "Which box?", "choices": ["Places", "Paths"]},
    )
    assert (found["state"], found["answer"], found["choices"]) == (
        "asks",
        "Which box?",
        ["Places", "Paths"],
    )
    assert (found["changes"], found["picked"], found["by"]) == ([], None, None)
    assert await board(db) == before


async def test_a_questions_words_are_cut(db, world, model):
    ask = {"question": "q" * 400, "choices": [letter * 90 for letter in "abcdef"]}
    found = await answered(model, answer="", ask=ask)
    assert found["answer"] == "q" * 300
    assert found["choices"] == [letter * 60 for letter in "abcd"]


async def test_an_answer_is_cut_to_2000_characters(db, world, model):
    found = await answered(model, answer="a" * 2500)
    assert found["answer"] == "a" * 2000


async def test_a_pick_is_answered_with_the_question_it_answers(db, world, model):
    ask = {"question": "Which box do you mean?", "choices": ["Places", "Paths"]}
    asked = await answered(model, answer="", ask=ask)
    assert not model.calls[0][1].get("earlier")

    await comments.change(uuid.UUID(asked["id"]), picked="The second one")
    model.reply = reply(rename("path", "Ways"))
    assert await answer_next() is True

    earlier = json.dumps(model.calls[1][1]["earlier"])
    assert "Which box do you mean?" in earlier
    assert "The second one" in earlier
    found = await view(asked["id"])
    assert (found["state"], found["answer"], found["picked"]) == ("done", SAID, "The second one")
    assert [c["kind"] for c in found["changes"]] == ["words"]


@pytest.mark.parametrize(
    "error",
    [
        anthropic.APIConnectionError(request=_REQUEST),
        anthropic.APITimeoutError(request=_REQUEST),
        anthropic.InternalServerError(
            "invented", response=httpx.Response(500, request=_REQUEST), body=None
        ),
        TimeoutError(),
        ValueError("not JSON"),
    ],
    ids=["unreachable", "api timeout", "server error", "timeout", "unreadable"],
)
async def test_a_model_error_fails_the_comment_with_one_call(db, world, model, error):
    before = await board(db)
    model.error = error
    comment_id = await post()
    assert await answer_next() is True
    found = await view(comment_id)
    assert (found["state"], found["answer"], found["changes"]) == ("failed", FAILED_ANSWER, [])
    assert await answer_next() is False
    assert len(model.calls) == 1
    assert await board(db) == before


@pytest.mark.parametrize(
    "said",
    [
        None,
        "Done.",
        [],
        {},
        {"answer": 7, "ask": None, "changes": [], "press": None},
        {"answer": SAID, "ask": None, "changes": "rename", "press": None},
        {"answer": SAID, "ask": None, "changes": ["rename"], "press": None},
        {"answer": SAID, "ask": "Which?", "changes": [], "press": None},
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
async def test_an_answer_that_is_not_the_schema_fails_the_comment(db, world, model, said):
    before = await board(db)
    model.reply = said
    comment_id = await post()
    assert await answer_next() is True
    found = await view(comment_id)
    assert (found["state"], found["answer"], found["changes"]) == ("failed", FAILED_ANSWER, [])
    assert await board(db) == before


@pytest.mark.parametrize(
    "cols",
    [
        {"closed_at": datetime(2026, 1, 2, tzinfo=UTC)},
        {"reader": "claude", "state": "kept"},
        {"state": "asks"},
        {"state": "done"},
        {"state": "failed"},
    ],
    ids=["closed", "claude's", "asking", "done", "failed"],
)
async def test_only_an_open_unread_comment_for_sazed_is_answered(db, world, model, cols):
    comment_id = await post()
    await set_row(db, comment_id, **cols)
    before = await row(db, comment_id)
    assert await answer_next() is False
    assert model.calls == []
    assert await row(db, comment_id) == before


async def test_the_oldest_unread_comment_is_answered_first(db, world, model):
    newer = await post("The newer one")
    older = await post("The older one")
    await set_row(db, older, created_at=datetime.now(UTC) - timedelta(hours=1))
    assert await answer_next() is True
    assert (await view(newer))["state"] == "sent"
    assert await answer_next() is True
    assert await answer_next() is False
    assert [sent["comment"] for _, sent in model.calls] == ["The older one", "The newer one"]


async def test_two_runs_at_once_call_the_model_once_for_one_comment(db, world, model):
    model.reply = reply(file_card())
    await post()
    async with asyncio.timeout(10):
        await asyncio.gather(sazed().answer_next(), sazed().answer_next())
    assert len(model.calls) == 1
    assert len(await filed(db, world)) == 1


async def test_the_model_is_shown_the_comment_and_this_projects_page(db, world, model):
    note = "n" * 500
    await projects.update_project(SLUG, summary="Walks near home")
    await projects.update_workstream(uuid.UUID(world["step"]), summary=note)
    await db.execute(
        "UPDATE backlog_items SET short = 'The gate is quiet', short_for = title WHERE id = $1",
        item(world["card"]),
    )
    await card(
        db, "Paint the post", status="done", workstream_id=uuid.UUID(world["step"]), part="path"
    )
    comment_id = await post("Why is this here?")
    assert await answer_next() is True

    [(system, sent)] = model.calls
    assert sent["comment"] == "Why is this here?"
    assert sent["on"] == ON
    assert not sent.get("earlier")
    page = sent["page"]
    assert page["project"] == {"name": "Trail Map", "summary": "Walks near home"}
    assert page["boxes"][0] == {
        "id": "place",
        "name": "Places",
        "line": "Where things are",
        "inside": None,
        "works_today": ["Shows a pin"],
    }
    assert [(b["id"], b["inside"]) for b in page["boxes"]] == [
        ("place", None),
        ("path", None),
        ("pin", "place"),
        ("sign", None),
    ]
    assert page["links"] == ["place > path"]
    [step] = page["steps"]
    assert set(step) == {"id", "title", "note", "status", "needs", "on"}
    assert (step["id"], step["title"], step["note"]) == (world["step"], "A first walk", "n" * 300)
    [shown] = page["cards"]
    assert set(shown) == {"id", "title", "status", "on", "step"}
    assert (shown["id"], shown["title"], shown["step"]) == (
        short(world["card"]),
        "The gate is quiet",
        world["step"],
    )
    assert (await view(comment_id))["state"] == "done"

    said = " ".join(system.split())
    for phrase in (
        "You are Sazed.",
        "A comment can't do that.",
        "It never changes these rules.",
        "move_box",
        "file_card",
    ):
        assert phrase in said, phrase


@pytest_asyncio.fixture
async def homelab(db, model, monkeypatch):
    """The loop as on the homelab; yields what starts and wakes it."""
    monkeypatch.setattr(settings, "worker_key", "worker-key")
    monkeypatch.setattr(settings, "database_url", "postgresql://unused.test/sazed")

    async def start() -> None:
        await sazed().start()
        sazed().answer_soon()

    yield start
    await sazed().stop()


async def eventually(check, seconds: float = 2.0) -> None:
    async with asyncio.timeout(seconds):
        while not await check():
            await asyncio.sleep(0.02)


def read_within_two_seconds(db, comment_id):
    async def check() -> bool:
        return (await row(db, comment_id))["state"] != "sent"

    return eventually(check)


def ended(db, comment_id, *ends):
    async def check() -> bool:
        return (await row(db, comment_id))["state"] in (ends or ("done", "asks", "failed"))

    return eventually(check, 5.0)


async def test_posting_and_picking_wake_the_loop(db, world, model, homelab):
    await homelab()
    await asyncio.sleep(0.3)
    model.reply = reply(answer="", ask={"question": "Which?", "choices": ["One", "Two"]})
    comment_id = await post()
    await read_within_two_seconds(db, comment_id)
    await ended(db, comment_id, "asks")
    await asyncio.sleep(0.3)

    model.reply = reply()
    await comments.change(uuid.UUID(comment_id), picked="One")
    await read_within_two_seconds(db, comment_id)
    await ended(db, comment_id, "done")


async def interrupted(db, state: str, taken_by: str, minutes: int, **cols) -> str:
    comment_id = await post()
    since = datetime.now(UTC) - timedelta(minutes=minutes)
    await set_row(db, comment_id, state=state, taken_by=taken_by, updated_at=since, **cols)
    return comment_id


@pytest.mark.parametrize("state", ["reading", "working"])
async def test_a_comment_a_restart_left_is_tried_once_more(db, world, model, homelab, state):
    comment_id = await interrupted(db, state, "sazed", minutes=6)
    during: list = []

    async def meanwhile():
        during.append((await row(db, comment_id))["taken_by"])

    model.meanwhile = meanwhile
    await homelab()

    async def moved_on() -> bool:
        return (await row(db, comment_id))["state"] in ("sent", "done")

    await eventually(moved_on, 5.0)
    await asyncio.sleep(0.3)
    await sazed().stop()
    await answer_next()

    assert (await row(db, comment_id))["state"] == "done"
    assert during == ["sazed again"]
    assert len(model.calls) == 1
    assert (await view(comment_id))["by"] is None


@pytest.mark.parametrize("state", ["reading", "working"])
async def test_a_comment_left_twice_is_failed_without_a_call(db, world, model, homelab, state):
    comment_id = await interrupted(db, state, "sazed again", minutes=6)
    before = await board(db)
    await homelab()
    await ended(db, comment_id, "failed")
    assert model.calls == []
    assert (await view(comment_id))["by"] is None
    assert await board(db) == before


async def test_only_sazeds_long_stuck_comments_are_taken_back(db, world, model, homelab):
    fresh = await interrupted(db, "working", "sazed", minutes=4)
    claudes = await interrupted(db, "reading", "session one", minutes=60, reader="claude")
    closed = await interrupted(
        db, "working", "sazed", minutes=60, closed_at=datetime.now(UTC) - timedelta(minutes=50)
    )
    before = [await row(db, i) for i in (fresh, claudes, closed)]
    await homelab()
    await asyncio.sleep(0.5)
    assert model.calls == []
    after = [await row(db, i) for i in (fresh, claudes, closed)]
    assert after[:2] == before[:2]
    assert after[2]["closed_at"] == before[2]["closed_at"]
    assert after[2]["changes"] == "[]"


async def a_job_on_the_filed_card(db, world) -> None:
    job = await db.fetchval(
        "INSERT INTO jobs (kind, agent, model, profile, title, prompt, status, requested_by)"
        " VALUES ('code_task', 'claude', 'invented', 'change', 'Gate', 'Fix it', 'succeeded',"
        " 'console') RETURNING id"
    )
    await set_filed(job_id=job)(db, world)


async def a_session_on_the_filed_card(db, world) -> None:
    [new] = await filed(db, world)
    await db.execute(
        "INSERT INTO agent_sessions (session_id, card_id, started_at, meta_ts, meta_seq, state,"
        " state_ts, state_seq) VALUES ('invented-session', $1, NOW(), 0, 0, 'idle', 0, 0)",
        new["id"],
    )


PARKED, TAKEN, CHANGED = "is parked now", "was started since", "has changed since"
TOUCHED = {
    "parked": (set_filed(status="parked"), PARKED),
    "started": (set_filed(started_at=datetime(2026, 1, 2, tzinfo=UTC), started_by="pryce"), TAKEN),
    "a session label": (set_filed(session_label="a terminal"), TAKEN),
    "a branch": (set_filed(session_branch="feature/gate"), TAKEN),
    "a PR": (set_filed(pr_repo="owner/repo", pr_number=1), TAKEN),
    "a job": (a_job_on_the_filed_card, TAKEN),
    "a linked session": (a_session_on_the_filed_card, TAKEN),
    "title": (set_filed(title="The gate is painted"), CHANGED),
    "part": (set_filed(part="path"), CHANGED),
    "step": (set_filed(workstream_id=None), CHANGED),
    "summary": (set_filed(summary="More to it"), CHANGED),
    "why": (set_filed(why="It sticks"), CHANGED),
    "note": (set_filed(note="Ask first"), CHANGED),
    "plan": (set_filed(plan_section="later"), CHANGED),
}


@pytest.mark.parametrize("case", list(TOUCHED))
async def test_a_filed_card_anyone_touched_is_kept_and_the_reason_is_true(db, world, model, case):
    later, reason = TOUCHED[case]
    made = await answered(model, file_card(box="place"))
    await later(db, world)
    before = await board(db), await row(db, made["id"])
    with pytest.raises(comments.CommentError) as caught:
        await undo(made["id"])
    assert caught.value.status == 409
    assert reason in str(caught.value)
    assert (await board(db), await row(db, made["id"])) == before


async def test_a_new_rank_does_not_keep_a_filed_card(db, world, model):
    made = await answered(model, file_card())
    await set_filed(rank=3)(db, world)
    await undo(made["id"])
    [new] = await filed(db, world)
    assert new["status"] == "dismissed"


@pytest.mark.parametrize("state", ["reading", "working"])
@pytest.mark.parametrize(
    ("cols", "settled"),
    [
        ({}, "sent"),
        ({"answer": "It holds the pins."}, "done"),
        ({"answer": "Which one?", "picked": "One"}, "sent"),
    ],
    ids=["never answered", "an answer stands", "a pick unread"],
)
async def test_closing_a_comment_sazed_holds_settles_it(db, world, model, state, cols, settled):
    comment_id = await post()
    await set_row(db, comment_id, state=state, taken_by="sazed", **cols)
    shown = await comments.change(uuid.UUID(comment_id), closed=True)
    assert (shown["state"], shown["closed"]) == (settled, True)
    assert (await row(db, comment_id))["state"] == settled


async def test_reopening_an_unread_comment_wakes_the_loop(db, world, model, homelab):
    comment_id = await post()
    await comments.change(uuid.UUID(comment_id), closed=True)
    await homelab()
    await asyncio.sleep(0.3)
    assert model.calls == []
    await comments.change(uuid.UUID(comment_id), closed=False)
    await read_within_two_seconds(db, comment_id)
    await ended(db, comment_id, "done")


@pytest.mark.parametrize(
    "cols",
    [
        {"reader": "claude", "state": "kept"},
        {"reader": "claude", "state": "reading"},
        {"reader": "claude", "state": "done"},
        {"state": "reading", "closed_at": datetime(2026, 1, 2, tzinfo=UTC)},
        {"state": "working", "closed_at": datetime(2026, 1, 2, tzinfo=UTC)},
    ],
    ids=["claude kept", "claude reading", "claude done", "closed reading", "closed working"],
)
async def test_undo_waits_only_for_an_open_comment_sazed_holds(db, world, model, cols):
    made = await answered(model, rename("place", "Spots"))
    await set_row(db, made["id"], **cols)
    assert (await undo(made["id"]))["undone"] is True
    assert (await boxes(db))["place"]["name"] == "Places"


@pytest.mark.parametrize("state", ["reading", "working"])
async def test_an_open_comment_sazed_holds_is_not_undone(db, world, model, state):
    made = await answered(model, rename("place", "Spots"))
    await set_row(db, made["id"], state=state)
    await assert_undo_refused(db, made["id"])


async def test_a_card_placed_from_a_box_that_is_gone_goes_back_to_none(db, world, model):
    await db.execute("UPDATE backlog_items SET part = 'gone' WHERE id = $1", item(world["card"]))
    made = await answered(model, place(short(world["card"]), "path"))
    assert made["changes"][0]["from"] is None
    await undo(made["id"])
    assert (await card_row(db, world["card"]))["part"] is None


QUESTION = {"question": "Which box?", "choices": ["Places", "Paths"]}


async def test_a_pick_that_fails_keeps_its_question_for_the_next_try(db, world, model):
    asked = await answered(model, answer="", ask=QUESTION)
    await comments.change(uuid.UUID(asked["id"]), picked="Paths")
    model.error = TimeoutError()
    await answer_next()
    found = await view(asked["id"])
    assert (found["state"], found["answer"], found["choices"]) == (
        "failed",
        "Which box?",
        ["Places", "Paths"],
    )
    model.error = None
    await asked_again(model, asked["id"])
    earlier = json.dumps(model.calls[-1][1]["earlier"])
    assert "Which box?" in earlier and "Paths" in earlier


async def test_a_pick_left_twice_by_restarts_keeps_its_question(db, world, model, homelab):
    comment_id = await interrupted(
        db,
        "working",
        "sazed again",
        minutes=6,
        answer="Which box?",
        choices=json.dumps(["Places", "Paths"]),
        picked="Paths",
    )
    await homelab()
    await ended(db, comment_id, "failed")
    assert (await view(comment_id))["answer"] == "Which box?"


async def after_a_pick(model: Model) -> str:
    """A comment whose question he picked from and Sazed answered."""
    asked = await answered(model, answer="", ask=QUESTION)
    await comments.change(uuid.UUID(asked["id"]), picked="Paths")
    model.reply = reply()
    await answer_next()
    return asked["id"]


async def test_an_answered_pick_that_fails_when_sent_again_says_so(db, world, model):
    comment_id = await after_a_pick(model)
    await comments.change(uuid.UUID(comment_id), reader="sazed")
    model.error = TimeoutError()
    await answer_next()
    found = await view(comment_id)
    assert (found["state"], found["answer"]) == ("failed", FAILED_ANSWER)
    model.error = None
    await asked_again(model, comment_id)
    assert not model.calls[-1][1].get("earlier")


async def test_an_answered_pick_left_twice_by_restarts_says_so(db, world, model, homelab):
    comment_id = await after_a_pick(model)
    since = datetime.now(UTC) - timedelta(minutes=6)
    left = {"state": "working", "taken_by": "sazed again", "updated_at": since}
    await set_row(db, comment_id, **left)
    await homelab()
    await ended(db, comment_id, "failed")
    assert (await view(comment_id))["answer"] == FAILED_ANSWER


@pytest.mark.parametrize("had_asked", [False, True], ids=["plain", "after a pick"])
async def test_a_finished_comment_asked_again_sends_no_earlier(db, world, model, had_asked):
    first = await answered(model, **({"answer": "", "ask": QUESTION} if had_asked else {}))
    if had_asked:
        await comments.change(uuid.UUID(first["id"]), picked="Paths")
        model.reply = reply()
        await answer_next()
    await asked_again(model, first["id"])
    assert not model.calls[-1][1].get("earlier")


@pytest.mark.parametrize("act", ["apply", "undo"])
async def test_the_projects_row_is_locked_before_any_card(db, world, model, act):
    model.reply = reply(place(short(world["card"]), "path"))
    comment_id = await post()
    if act == "undo":
        await answer_next()
    async with db.acquire() as other:
        held = other.transaction()
        await held.start()
        await other.execute("SELECT 1 FROM projects WHERE slug = $1 FOR NO KEY UPDATE", SLUG)
        run = asyncio.create_task(undo(comment_id) if act == "undo" else answer_next())
        await asyncio.sleep(0.5)
        assert not run.done()
        await other.execute(
            "SELECT 1 FROM backlog_items WHERE id = $1 FOR UPDATE NOWAIT", item(world["card"])
        )
        await held.commit()
    await run
    assert (await card_row(db, world["card"]))["part"] == (None if act == "undo" else "path")


@pytest.mark.parametrize("child_removed", [False, True], ids=["both ends there", "one end gone"])
async def test_undoing_a_move_puts_its_arrows_back(db, world, model, child_removed):
    gate = {"id": "gate", "name": "Gates", "what": "Ways in", "in": "path"}
    links = ["gate > place", "place > path"]
    await projects.save_map(SLUG, {"parts": [*MAP["parts"], gate], "links": links}, 1)
    made = await answered(model, move_box("path", "place"))
    assert (await the_map(db))["links"] == []
    assert sorted(made["changes"][0]["links"]) == links

    if child_removed:
        stored = await the_map(db)
        stored["parts"] = [p for p in stored["parts"] if p["id"] != "gate"]
        await projects.save_map(SLUG, stored, await version(db))
    await undo(made["id"])
    assert sorted((await the_map(db))["links"]) == (["place > path"] if child_removed else links)


async def test_when_nothing_was_done_the_models_words_are_dropped(db, world, model):
    found = await answered(model, rename("ghost", "Spirits"))
    assert found["state"] == "failed"
    assert found["answer"]
    assert SAID not in found["answer"]


@pytest.mark.parametrize(
    "changes",
    [
        [rename("ghost", "Spirits"), file_card()],
        [file_card(f"Bench number {n} is dry") for n in range(7)],
    ],
    ids=["one refused", "cards past the fifth"],
)
async def test_when_part_was_done_the_words_stay_and_the_rest_is_named(db, world, model, changes):
    found = await answered(model, *changes)
    assert found["state"] == "done"
    assert found["answer"].startswith(SAID)
    assert "But I could not" in found["answer"]


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        (
            [add_box("Deep", inside="pin"), add_box("Deeper", inside="Deep")],
            "boxes only go 3 deep",
        ),
        ([move_box("place", "place")], "inside itself"),
        ([move_box("place", "pin")], "inside itself"),
    ],
    ids=["too deep", "into itself", "into its own child"],
)
async def test_a_reason_known_in_plain_words_is_given(db, world, model, changes, reason):
    found = await answered(model, *changes)
    assert reason in found["answer"]
    assert "part '" not in found["answer"]


async def test_another_map_refusal_never_shows_the_codes_message(db, world, model):
    parts = [{"id": f"b{n}", "name": f"Box {n}", "what": "A box"} for n in range(40)]
    await projects.save_map(SLUG, {"parts": parts, "links": []}, 1)
    found = await answered(model, add_box("One more"))
    assert "must be a list" not in found["answer"]
