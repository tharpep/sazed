"""Project comments on Postgres: migration 065, the four routes on real rows and what a session
for Claude is given. Runs where TEST_DATABASE_URL is set.

Interface under test: the routes under /board, and
`comments.open_for_claude(project_id, taken_by=None) -> list`.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.board import comments, projects
from app.config import settings
from app.main import app

SLUG = "trail-map"
OTHER = "river-map"
ON = {"kind": "part", "id": "place", "name": "Places"}
STATES = ["sent", "reading", "working", "asks", "done", "failed", "kept"]
UNREAD = {"sazed": "sent", "claude": "kept"}
SAZEDS = ("sent", "working")
VIEW_KEYS = {
    "id", "project", "on", "text", "reader", "state", "answer", "choices", "picked", "changes",
    "press", "by", "undone", "closed", "at", "updated_at",
}  # fmt: skip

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


@pytest.fixture
async def base(pool):
    for statement in _CLEAR:
        await pool.execute(statement)
    return pool


@pytest.fixture
async def http(monkeypatch):
    monkeypatch.setattr(settings, "api_key", "")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def project(pool, slug: str = SLUG) -> uuid.UUID:
    await projects.create_project(slug=slug, title=slug.replace("-", " ").title())
    return await pool.fetchval("SELECT id FROM projects WHERE slug = $1", slug)


async def post(http, reader: str = "sazed", text: str = "Why this one?", slug=SLUG, on=ON) -> dict:
    body = {"on": on, "text": text, "reader": reader}
    response = await http.post(f"/board/projects/{slug}/comments", json=body)
    assert response.status_code == 201, response.text
    return response.json()


async def set_row(pool, comment_id: str, **cols) -> None:
    sets = ", ".join(f"{name} = ${i}" for i, name in enumerate(cols, start=2))
    await pool.execute(
        f"UPDATE project_comments SET {sets} WHERE id = $1", uuid.UUID(comment_id), *cols.values()
    )


async def stored(pool, comment_id: str) -> dict:
    found = await pool.fetchrow(
        "SELECT * FROM project_comments WHERE id = $1", uuid.UUID(comment_id)
    )
    return dict(found)


async def make(pool, http, reader: str, state: str, **cols) -> str:
    """A comment already in `state`; its id."""
    comment_id = (await post(http, reader))["id"]
    await set_row(pool, comment_id, state=state, **cols)
    return comment_id


async def listed(http, slug: str = SLUG) -> list[dict]:
    response = await http.get(f"/board/projects/{slug}/comments")
    assert response.status_code == 200, response.text
    assert set(response.json()) == {"comments"}
    return response.json()["comments"]


async def patch(http, comment_id: str, **body) -> httpx.Response:
    return await http.patch(f"/board/comments/{comment_id}", json=body)


async def answer(http, comment_id: str, **body) -> httpx.Response:
    reply = {"by": "session one", "answer": "It holds the pins.", "state": "done"} | body
    return await http.post(f"/board/comments/{comment_id}/answer", json=reply)


async def assert_refused(pool, comment_id: str, send) -> None:
    """`send` is answered 409 with a reason, and the row is as it was."""
    before = await stored(pool, comment_id)
    response = await send
    assert response.status_code == 409, response.text
    assert isinstance(response.json()["detail"], str) and response.json()["detail"]
    assert await stored(pool, comment_id) == before


def ago(**span) -> datetime:
    return datetime.now(UTC) - timedelta(**span)


async def test_the_table_has_the_contracts_columns(base):
    found = {
        r["column_name"]: (r["data_type"], r["column_default"])
        for r in await base.fetch(
            "SELECT column_name, data_type, column_default FROM information_schema.columns"
            " WHERE table_name = 'project_comments'"
        )
    }
    kinds = {
        "uuid": ["id", "project_id"],
        "text": [
            "on_kind", "on_id", "on_name", "text", "reader", "state", "answer", "picked",
            "press", "taken_by",
        ],
        "jsonb": ["choices", "changes"],
        "timestamp with time zone": ["undone_at", "closed_at", "created_at", "updated_at"],
    }  # fmt: skip
    for kind, names in kinds.items():
        for name in names:
            assert name in found, name
            assert found[name][0] == kind, name
    assert (found["changes"][1] or "").startswith("'[]'")


async def test_open_comments_are_indexed_by_project(base):
    defs = [
        r["indexdef"]
        for r in await base.fetch(
            "SELECT indexdef FROM pg_indexes WHERE tablename = 'project_comments'"
        )
    ]
    assert any("(project_id" in d and "closed_at IS NULL" in d for d in defs), defs


async def test_a_projects_comments_go_when_the_project_does(base, http):
    await project(base)
    await post(http)
    await base.execute("DELETE FROM projects WHERE slug = $1", SLUG)
    assert await base.fetchval("SELECT count(*) FROM project_comments") == 0


@pytest.mark.parametrize(("reader", "state"), UNREAD.items())
async def test_a_new_comment_answers_201_with_its_view_and_starts_unread(base, http, reader, state):
    pid = await project(base)
    view = await post(http, reader, "Why this one?")
    assert set(view) == VIEW_KEYS
    assert {k: view[k] for k in VIEW_KEYS - {"id", "choices", "at", "updated_at"}} == {
        "project": SLUG,
        "on": ON,
        "text": "Why this one?",
        "reader": reader,
        "state": state,
        "answer": None,
        "picked": None,
        "changes": [],
        "press": None,
        "by": None,
        "undone": False,
        "closed": False,
    }
    assert view["choices"] in (None, [])
    row = await stored(base, view["id"])
    assert (row["project_id"], row["on_kind"], row["on_id"], row["on_name"]) == (
        pid,
        "part",
        "place",
        "Places",
    )
    assert (row["text"], row["reader"], row["state"]) == ("Why this one?", reader, state)
    assert (row["taken_by"], row["closed_at"], row["undone_at"]) == (None, None, None)
    assert datetime.fromisoformat(view["at"]) == row["created_at"]
    assert datetime.fromisoformat(view["updated_at"]) == row["updated_at"]
    assert await listed(http) == [view]


@pytest.mark.parametrize(
    "on",
    [
        {"kind": "part", "id": "ghost", "name": "Ghosts"},
        {"kind": "step", "id": "gone-step", "name": "A first walk"},
        {"kind": "past", "id": "old-step", "name": "The first survey"},
        {"kind": "project", "id": SLUG, "name": "Trail Map"},
    ],
    ids=["part", "step", "past", "project"],
)
async def test_a_comment_keeps_what_it_was_pinned_to_known_or_not(base, http, on):
    await project(base)
    assert (await post(http, on=on))["on"] == on
    [view] = await listed(http)
    assert view["on"] == on


@pytest.mark.parametrize("text", ["a", "a" * 2000], ids=["1 character", "2,000 characters"])
async def test_a_comments_text_is_stored_whole_at_its_limits(base, http, text):
    await project(base)
    view = await post(http, text=text)
    assert (await stored(base, view["id"]))["text"] == text


async def test_a_comment_sent_twice_under_one_id_is_stored_once(base, http):
    await project(base)
    sent = {"id": str(uuid.uuid4()), "on": ON, "text": "Why?", "reader": "sazed"}
    first = await http.post(f"/board/projects/{SLUG}/comments", json=sent)
    await set_row(base, sent["id"], state="done", answer="It holds the pins.")
    again = await http.post(f"/board/projects/{SLUG}/comments", json=sent)
    assert (first.status_code, again.status_code) == (201, 201)
    assert first.json()["id"] == again.json()["id"] == sent["id"]
    assert again.json()["answer"] == "It holds the pins."
    assert len(await listed(http)) == 1


async def test_an_id_used_on_another_project_is_refused(base, http):
    await project(base)
    await project(base, "river-map")
    sent = {"id": (await post(http))["id"], "on": ON, "text": "Why?", "reader": "sazed"}
    await assert_refused(
        base, sent["id"], http.post("/board/projects/river-map/comments", json=sent)
    )
    assert await listed(http, "river-map") == []


async def test_an_unknown_project_is_404_and_nothing_is_written(base, http):
    await project(base)
    assert (await http.get("/board/projects/ghost/comments")).status_code == 404
    body = {"on": ON, "text": "Why?", "reader": "sazed"}
    assert (await http.post("/board/projects/ghost/comments", json=body)).status_code == 404
    assert await base.fetchval("SELECT count(*) FROM project_comments") == 0


async def test_a_project_nobody_commented_on_lists_none(base, http):
    await project(base)
    assert await listed(http) == []


async def test_the_list_holds_this_projects_open_and_lately_closed_newest_first(base, http):
    await project(base)
    await project(base, OTHER)
    await post(http, slug=OTHER)
    ages = {
        "open, a year old": (400, None),
        "closed 29 days ago": (50, 29),
        "closed 31 days ago": (40, 31),
        "open, 3 days old": (3, None),
        "closed today, 10 days old": (10, 0),
        "open, a day old": (1, None),
        "closed long ago": (200, 90),
    }
    for text, (made, closed) in ages.items():
        view = await post(http, text=text)
        await set_row(
            base,
            view["id"],
            created_at=ago(days=made),
            closed_at=None if closed is None else ago(days=closed),
        )
    found = await listed(http)
    assert [(c["text"], c["closed"]) for c in found] == [
        ("open, a day old", False),
        ("open, 3 days old", False),
        ("closed today, 10 days old", True),
        ("closed 29 days ago", True),
        ("open, a year old", False),
    ]
    assert {c["project"] for c in found} == {SLUG}


async def test_a_change_to_an_old_comment_does_not_move_it_up_the_list(base, http):
    await project(base)
    old = (await post(http, text="first"))["id"]
    new = (await post(http, text="second"))["id"]
    await set_row(base, old, created_at=ago(days=2), updated_at=ago(days=2))
    await set_row(base, new, created_at=ago(days=1), updated_at=ago(days=1))
    assert (await patch(http, old, text="first, reworded")).status_code == 200
    assert [c["id"] for c in await listed(http)] == [new, old]


async def test_the_view_carries_everything_stored_on_a_comment(base, http):
    await project(base)
    view = await post(http, "claude")
    card = f"item:{uuid.uuid4()}"
    changes = [
        {"kind": "words", "part": "place", "field": "name", "from": "Spots", "to": "Places"},
        {"kind": "card", "card": {"id": card, "title": "Oil the gate", "part": "place"}},
    ]
    await set_row(
        base,
        view["id"],
        state="done",
        answer="Renamed it.",
        choices=json.dumps(["Keep", "Drop"]),
        picked="Keep",
        changes=json.dumps(changes),
        press=card,
        taken_by="session one",
        undone_at=ago(hours=1),
        closed_at=ago(minutes=5),
    )
    [found] = await listed(http)
    assert set(found) == VIEW_KEYS
    assert found == view | {
        "state": "done",
        "answer": "Renamed it.",
        "choices": ["Keep", "Drop"],
        "picked": "Keep",
        "changes": changes,
        "press": card,
        "by": "session one",
        "undone": True,
        "closed": True,
        "updated_at": found["updated_at"],
    }


@pytest.mark.parametrize("state", STATES)
async def test_pryce_closes_a_comment_in_any_state(base, http, state):
    await project(base)
    reader = "sazed" if state in SAZEDS else "claude"
    comment_id = await make(base, http, reader, state, updated_at=ago(days=1))
    response = await patch(http, comment_id, closed=True)
    assert response.status_code == 200, response.text
    assert set(response.json()) == VIEW_KEYS
    settled = "sent" if state == "working" else state
    assert (response.json()["closed"], response.json()["state"]) == (True, settled)
    row = await stored(base, comment_id)
    assert row["closed_at"] is not None
    assert row["updated_at"] > ago(hours=1)


async def test_a_closed_comment_can_be_opened_again(base, http):
    await project(base)
    comment_id = await make(base, http, "claude", "done", closed_at=ago(days=1))
    response = await patch(http, comment_id, closed=False)
    assert response.status_code == 200, response.text
    assert response.json()["closed"] is False
    assert (await stored(base, comment_id))["closed_at"] is None


@pytest.mark.parametrize("picked", ["Keep", "a" * 200], ids=["a listed choice", "200 of his own"])
@pytest.mark.parametrize(("reader", "state"), UNREAD.items())
async def test_a_pick_answers_an_asks_and_puts_it_back_to_unread(base, http, reader, state, picked):
    await project(base)
    choices = json.dumps(["Keep", "Drop"])
    comment_id = await make(base, http, reader, "asks", answer="Keep it?", choices=choices)
    response = await patch(http, comment_id, picked=picked)
    assert response.status_code == 200, response.text
    view = response.json()
    assert (view["picked"], view["state"], view["reader"]) == (picked, state, reader)
    row = await stored(base, comment_id)
    assert (row["picked"], row["state"]) == (picked, state)


@pytest.mark.parametrize(
    ("reader", "state"),
    [
        ("sazed", "sent"),
        ("claude", "kept"),
        ("claude", "reading"),
        ("sazed", "working"),
        ("claude", "done"),
        ("sazed", "failed"),
    ],
)
async def test_a_pick_on_a_comment_that_asks_nothing_is_409(base, http, reader, state):
    await project(base)
    comment_id = await make(base, http, reader, state)
    await assert_refused(base, comment_id, patch(http, comment_id, picked="Keep"))


@pytest.mark.parametrize(
    ("reader", "state", "to"),
    [
        ("sazed", "sent", "claude"),
        ("claude", "kept", "sazed"),
        ("sazed", "asks", "claude"),
        ("claude", "asks", "sazed"),
        ("sazed", "done", "claude"),
        ("sazed", "failed", "claude"),
        ("claude", "done", "sazed"),
        ("sazed", "failed", "sazed"),
        ("claude", "done", "claude"),
    ],
)
async def test_a_comment_handed_over_or_asked_again_is_unread(base, http, reader, state, to):
    await project(base)
    comment_id = await make(base, http, reader, state)
    response = await patch(http, comment_id, reader=to)
    assert response.status_code == 200, response.text
    assert (response.json()["reader"], response.json()["state"]) == (to, UNREAD[to])
    row = await stored(base, comment_id)
    assert (row["reader"], row["state"]) == (to, UNREAD[to])


@pytest.mark.parametrize(
    ("reader", "state", "to"),
    [
        ("claude", "reading", "sazed"),
        ("sazed", "reading", "claude"),
        ("sazed", "working", "claude"),
        ("sazed", "working", "sazed"),
    ],
)
async def test_a_comment_being_read_or_worked_on_cannot_change_reader(
    base, http, reader, state, to
):
    await project(base)
    comment_id = await make(base, http, reader, state)
    await assert_refused(base, comment_id, patch(http, comment_id, reader=to))


@pytest.mark.parametrize(("reader", "state"), UNREAD.items())
async def test_the_text_of_an_unread_comment_can_be_changed(base, http, reader, state):
    await project(base)
    comment_id = await make(base, http, reader, state)
    response = await patch(http, comment_id, text="b" * 2000)
    assert response.status_code == 200, response.text
    assert (response.json()["text"], response.json()["state"]) == ("b" * 2000, state)
    assert (await stored(base, comment_id))["text"] == "b" * 2000


@pytest.mark.parametrize("state", ["reading", "working", "asks", "done", "failed"])
async def test_the_text_of_a_comment_that_was_read_stays(base, http, state):
    await project(base)
    comment_id = await make(base, http, "sazed" if state in SAZEDS else "claude", state)
    await assert_refused(base, comment_id, patch(http, comment_id, text="Something else"))


async def test_a_change_with_a_refused_part_changes_nothing(base, http):
    await project(base)
    comment_id = await make(base, http, "claude", "done")
    await assert_refused(
        base, comment_id, patch(http, comment_id, closed=True, text="Something else")
    )


@pytest.mark.parametrize("to", ["done", "asks", "failed"])
@pytest.mark.parametrize("state", ["kept", "reading"])
async def test_an_agent_answers_a_comment_for_claude(base, http, state, to):
    await project(base)
    comment_id = await make(base, http, "claude", state, updated_at=ago(days=1))
    response = await answer(http, comment_id, state=to, answer="Because of the pins.")
    assert response.status_code == 200, response.text
    view = response.json()
    assert set(view) == VIEW_KEYS
    assert (view["state"], view["answer"], view["by"], view["closed"]) == (
        to,
        "Because of the pins.",
        "session one",
        False,
    )
    row = await stored(base, comment_id)
    assert (row["state"], row["answer"], row["taken_by"], row["closed_at"]) == (
        to,
        "Because of the pins.",
        "session one",
        None,
    )
    assert row["updated_at"] > ago(hours=1)


@pytest.mark.parametrize("state", ["asks", "done", "failed"])
async def test_an_open_comment_can_be_answered_again(base, http, state):
    await project(base)
    comment_id = await make(base, http, "claude", state, answer="The first answer.")
    response = await answer(http, comment_id, answer="A better one.")
    assert response.status_code == 200, response.text
    assert (response.json()["state"], response.json()["answer"]) == ("done", "A better one.")


@pytest.mark.parametrize("body", [{"text": "Else"}, {"picked": "Keep"}, {"reader": "sazed"}])
async def test_a_closed_comment_takes_no_change_but_reopening(base, http, body):
    await project(base)
    state = "kept" if "text" in body else "asks"
    comment_id = await make(base, http, "claude", state, closed_at=ago(minutes=1))
    await assert_refused(base, comment_id, patch(http, comment_id, **body))
    assert (await patch(http, comment_id, closed=False, **body)).status_code == 200


@pytest.mark.parametrize("late", ["done", "asks"])
async def test_a_late_answer_does_not_bury_an_unread_pick(base, http, late):
    await project(base)
    comment_id = await make(base, http, "claude", "asks", choices=json.dumps(["Keep", "Drop"]))
    assert (await patch(http, comment_id, picked="Drop")).status_code == 200
    await assert_refused(base, comment_id, answer(http, comment_id, state=late))


async def test_a_new_question_clears_the_old_pick(base, http):
    await project(base)
    comment_id = await make(base, http, "claude", "reading", picked="Drop")
    response = await answer(http, comment_id, state="asks", choices=["Now", "Later"])
    assert response.status_code == 200, response.text
    assert response.json()["picked"] is None


async def test_an_answer_keeps_its_choices_and_the_card_to_open(base, http):
    await project(base)
    comment_id = await make(base, http, "claude", "reading")
    choices = [letter * 60 for letter in "abcd"]
    card = f"item:{uuid.uuid4()}"
    response = await answer(http, comment_id, state="asks", choices=choices, press=card)
    assert response.status_code == 200, response.text
    assert (response.json()["choices"], response.json()["press"]) == (choices, card)
    [view] = await listed(http)
    assert (view["choices"], view["press"]) == (choices, card)


@pytest.mark.parametrize("state", ["sent", "working", "asks", "done"])
async def test_a_comment_for_sazed_takes_no_answer_from_an_agent(base, http, state):
    await project(base)
    comment_id = await make(base, http, "sazed", state)
    await assert_refused(base, comment_id, answer(http, comment_id))


@pytest.mark.parametrize("state", ["kept", "reading", "done"])
async def test_a_closed_comment_takes_no_answer(base, http, state):
    await project(base)
    comment_id = await make(base, http, "claude", state, closed_at=ago(minutes=1))
    await assert_refused(base, comment_id, answer(http, comment_id))


async def test_a_comment_never_touches_the_card_it_names(base, http):
    await project(base)
    item = await base.fetchval(
        "INSERT INTO backlog_items (type, status, title, fingerprint, source)"
        " VALUES ('planned', 'shortlisted', 'Oil the gate', 'oil the gate', 'console')"
        " RETURNING id"
    )
    card = f"item:{item}"

    async def board_rows() -> list:
        return [
            dict(await base.fetchrow("SELECT * FROM backlog_items WHERE id = $1", item)),
            await base.fetchval("SELECT count(*) FROM card_events"),
            await base.fetchval("SELECT count(*) FROM jobs"),
        ]

    before = await board_rows()
    view = await post(http, "claude", "Approve it, start it and close it.")
    assert (await answer(http, view["id"], press=card)).status_code == 200
    assert (await patch(http, view["id"], closed=True)).status_code == 200
    assert await board_rows() == before


async def claude_mix(base, http) -> tuple[uuid.UUID, dict[str, str]]:
    """A project with a comment of every sort, by name; only two are Claude's to read."""
    pid = await project(base)
    await project(base, OTHER)
    ids = {
        "kept": await make(base, http, "claude", "kept"),
        "reading": await make(base, http, "claude", "reading", taken_by="session one"),
        "closed kept": await make(base, http, "claude", "kept", closed_at=ago(minutes=1)),
        "closed reading": await make(base, http, "claude", "reading", closed_at=ago(minutes=1)),
        "asks": await make(base, http, "claude", "asks"),
        "done": await make(base, http, "claude", "done"),
        "failed": await make(base, http, "claude", "failed"),
        "sazed sent": await make(base, http, "sazed", "sent"),
        "sazed reading": await make(base, http, "sazed", "reading"),
        "another project's": (await post(http, "claude", slug=OTHER))["id"],
    }
    return pid, ids


def given(found: list) -> list[str]:
    return sorted(str(c["id"]) for c in found)


async def everything(base, ids: dict[str, str]) -> dict[str, dict]:
    return {name: await stored(base, comment_id) for name, comment_id in ids.items()}


async def test_claude_is_shown_its_kept_and_reading_comments_and_nothing_changes(base, http):
    pid, ids = await claude_mix(base, http)
    before = await everything(base, ids)
    found = await comments.open_for_claude(pid)
    assert given(found) == sorted([ids["kept"], ids["reading"]])
    assert await everything(base, ids) == before


async def test_a_session_given_the_comments_marks_the_kept_ones_reading(base, http):
    pid, ids = await claude_mix(base, http)
    before = await everything(base, ids)
    found = await comments.open_for_claude(pid, taken_by="session two")
    assert given(found) == sorted([ids["kept"], ids["reading"]])
    after = await everything(base, ids)
    assert (after["kept"]["state"], after["kept"]["taken_by"]) == ("reading", "session two")
    assert after["reading"] == before["reading"]
    for name in set(ids) - {"kept", "reading"}:
        assert after[name] == before[name], name
    assert given(await comments.open_for_claude(pid)) == given(found)


async def test_a_project_with_nothing_for_claude_gives_an_empty_list(base, http):
    pid = await project(base)
    await post(http, "sazed")
    assert await comments.open_for_claude(pid) == []
    assert await comments.open_for_claude(pid, taken_by="session one") == []


async def test_a_comment_goes_to_claude_is_answered_picked_up_again_and_closed(base, http):
    pid = await project(base)
    comment_id = (await post(http, "claude"))["id"]

    [first] = await comments.open_for_claude(pid, taken_by="session one")
    assert str(first["id"]) == comment_id
    [view] = await listed(http)
    assert (view["state"], view["by"]) == ("reading", "session one")

    asked = await answer(http, comment_id, state="asks", choices=["Keep", "Drop"])
    assert asked.status_code == 200
    assert await comments.open_for_claude(pid) == []

    assert (await patch(http, comment_id, picked="Drop")).json()["state"] == "kept"
    [again] = await comments.open_for_claude(pid, taken_by="session two")
    assert str(again["id"]) == comment_id
    [view] = await listed(http)
    assert (view["state"], view["by"], view["picked"]) == ("reading", "session two", "Drop")

    done = await answer(http, comment_id, by="session two", answer="Dropped it.")
    assert (done.json()["state"], done.json()["closed"]) == ("done", False)
    assert (await patch(http, comment_id, closed=True)).status_code == 200
    assert await comments.open_for_claude(pid) == []
    [view] = await listed(http)
    assert (view["closed"], view["answer"]) == (True, "Dropped it.")
