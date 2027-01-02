"""Start and finish work in one call each, on real rows; runs where TEST_DATABASE_URL is set."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.board import autolink, plans, projects
from app.config import settings
from app.main import app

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

REPO = "someone/garden"
BODY = (
    "# The next walks\n\nWhat gets built next.\n\n"
    "## The gate {#gate}\n\nHang it.\n\n## The pond {#pond}\n\nFill it.\n"
)
SECTIONS = [
    {"id": "the-next-walks", "title": "The next walks"},
    {"id": "gate", "title": "The gate"},
    {"id": "pond", "title": "The pond"},
]
ANSWER = {
    "project",
    "waits",
    "step",
    "plan",
    "card",
    "taken",
    "not_taken",
    "held_by",
    "ready",
    "needs_yes",
    "comments",
}


@pytest.fixture
async def db(pool):
    for statement in _CLEAR:
        await pool.execute(statement)
    return pool


@pytest.fixture
async def http(db, monkeypatch):
    monkeypatch.setattr(settings, "api_key", "")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


async def project(slug: str = "garden", **fields) -> None:
    await projects.create_project(slug=slug, title=slug.title(), **fields)


async def step(slug: str = "garden", title: str = "A first walk", **fields) -> str:
    return (await projects.create_workstream(slug, title=title, **fields))["id"]


async def walks(slug: str = "garden-walks", owner: str = "garden") -> uuid.UUID:
    made = await plans.create(
        slug=slug,
        title="The next walks",
        body=BODY,
        author="pryce",
        reason="first draft",
        project=owner,
        state="active",
    )
    return uuid.UUID(str(made["id"]))


async def card(db, ws: str | None, title: str, **cols) -> str:
    base = {
        "type": "planned",
        "status": "new",
        "title": title,
        "fingerprint": f"{title} {uuid.uuid4()}".lower(),
        "source": "console",
        "workstream_id": uuid.UUID(ws) if ws else None,
    } | cols
    marks = ", ".join(f"${i}" for i in range(1, len(base) + 1))
    found = await db.fetchval(
        f"INSERT INTO backlog_items ({', '.join(base)}) VALUES ({marks}) RETURNING id",
        *base.values(),
    )
    return f"item:{found}"


async def approved(db, ws: str, title: str, **cols) -> str:
    said = {"plan_approved_at": datetime.now(UTC), "plan_approved_by": "pryce"}
    return await card(db, ws, title, **said, **cols)


def key(card_id: str) -> uuid.UUID:
    return uuid.UUID(card_id.removeprefix("item:"))


async def stored(db, card_id: str) -> dict:
    return dict(await db.fetchrow("SELECT * FROM backlog_items WHERE id = $1", key(card_id)))


async def stored_project(db, slug: str = "garden") -> dict:
    return dict(await db.fetchrow("SELECT * FROM projects WHERE slug = $1", slug))


async def age(db, card_id: str, **delta) -> None:
    await db.execute(
        "UPDATE backlog_items SET updated_at = $2 WHERE id = $1",
        key(card_id),
        datetime.now(UTC) - timedelta(**delta),
    )


async def report(
    db,
    *,
    card_id: str | None = None,
    branch: str | None = None,
    state: str = "running",
    silent: timedelta = timedelta(0),
    question: str | None = None,
) -> None:
    now = datetime.now(UTC)
    ts = now.timestamp()
    await db.execute(
        "INSERT INTO agent_sessions (session_id, card_id, branch, started_at, last_heard_at,"
        " meta_ts, meta_seq, state, state_ts, state_seq, question, question_ts, question_seq)"
        " VALUES ('abcdef12-0000', $1, $2, $3, $4, $5, 1, $6, $5, 1, $7, $8, $9)",
        key(card_id) if card_id else None,
        branch,
        now - timedelta(hours=3),
        now - silent,
        ts,
        state,
        question,
        ts if question else None,
        1 if question else None,
    )


async def start(http, **body) -> dict:
    response = await http.post("/work/start", json=body)
    assert response.status_code == 200, response.text
    return response.json()


async def finish(http, card_id: str, outcome: str, **body):
    return await http.post("/work/finish", json={"card": card_id, "outcome": outcome, **body})


def moment(value: str) -> datetime:
    return datetime.fromisoformat(value)


async def garden(db) -> tuple[str, str]:
    """A project with one step and one triaged card; the step's and the card's ids."""
    await project(repos=[REPO])
    ws = await step()
    return ws, await card(db, ws, "Hang the gate")


@pytest.mark.parametrize("status", ["new", "approved", "done", "dismissed", "parked", "stale"])
async def test_a_short_id_finds_a_card_in_any_state(db, http, status):
    found = await card(db, None, "Hang the gate", status=status)
    response = await http.get(f"/work/ids/{str(key(found))[:8]}")
    assert (response.status_code, response.json()) == (200, {"id": found})


async def job(db, job_id: str, title: str) -> None:
    await db.execute(
        "INSERT INTO jobs (id, kind, agent, model, profile, title, prompt, status, requested_by)"
        " VALUES ($1, 'research', 'agy', 'flash', 'research', $2, 'Look.', 'succeeded', 'console')",
        uuid.UUID(job_id),
        title,
    )


async def test_a_short_id_finds_a_job(db, http):
    await job(db, "bbbbbbbb-0000-4000-8000-000000000001", "Look up gates")
    response = await http.get("/work/ids/bbbbbbbb")
    assert response.status_code == 200
    assert response.json() == {"id": "job:bbbbbbbb-0000-4000-8000-000000000001"}


async def test_a_short_id_nothing_starts_with_is_404(db, http):
    await card(db, None, "Hang the gate", id=uuid.UUID("aaaaaaaa-0000-4000-8000-000000000001"))
    response = await http.get("/work/ids/cccccccc")
    assert response.status_code == 404
    assert response.json()["detail"] != "Not Found"


async def test_a_short_id_two_cards_share_names_both(db, http):
    for n, title in ((1, "Hang the gate"), (2, "Fill the pond")):
        own = uuid.UUID(f"aaaaaaaa-0000-4000-8000-00000000000{n}")
        await card(db, None, title, id=own, status="done" if n == 2 else "new")
    response = await http.get("/work/ids/aaaaaaaa")
    assert response.status_code == 409
    assert sorted(response.json()["candidates"], key=lambda c: c["id"]) == [
        {"id": "item:aaaaaaaa-0000-4000-8000-000000000001", "title": "Hang the gate"},
        {"id": "item:aaaaaaaa-0000-4000-8000-000000000002", "title": "Fill the pond"},
    ]


async def test_a_short_id_a_card_and_a_job_share_names_both(db, http):
    own = uuid.UUID("aaaaaaaa-0000-4000-8000-000000000001")
    await card(db, None, "Hang the gate", id=own)
    await job(db, "aaaaaaaa-0000-4000-8000-000000000002", "Look up gates")
    response = await http.get("/work/ids/aaaaaaaa")
    assert response.status_code == 409
    assert {c["id"] for c in response.json()["candidates"]} == {
        "item:aaaaaaaa-0000-4000-8000-000000000001",
        "job:aaaaaaaa-0000-4000-8000-000000000002",
    }


async def test_start_hands_over_claudes_comments_and_a_look_leaves_them_unread(db, http):
    await project()
    on = {"kind": "project", "id": "garden", "name": "Garden"}
    for reader in ("claude", "sazed"):
        body = {"on": on, "text": f"For {reader}", "reader": reader}
        made = await http.post("/board/projects/garden/comments", json=body)
        assert made.status_code == 201, made.text

    async def given(**fields) -> list[tuple]:
        got = await start(http, project="garden", **fields)
        return [(c["text"], c["state"], c["by"]) for c in got["comments"]]

    assert await given(take=False) == [("For claude", "kept", None)]
    finished = await card(db, await step(), "Dig the bed", status="done")
    assert await given(card=finished) == [("For claude", "kept", None)]
    assert await given(session="walk-1") == [("For claude", "reading", "walk-1")]
    assert await given(session="walk-2") == [("For claude", "reading", "walk-1")]

    [claudes] = (await start(http, project="garden", take=False))["comments"]
    reply = {"by": "walk-2", "answer": "Which gate?", "state": "asks", "choices": ["Oak", "Ash"]}
    path = f"/board/comments/{claudes['id']}"
    assert (await http.post(f"{path}/answer", json=reply)).status_code == 200
    assert await given() == []
    assert (await http.patch(path, json={"picked": "Oak"})).status_code == 200
    assert await given(session="walk-3") == [("For claude", "reading", "walk-3")]
    done = reply | {"answer": "Oak it is.", "state": "done", "choices": None}
    assert (await http.post(f"{path}/answer", json=done)).status_code == 200


async def test_a_free_card_is_taken_and_the_answer_holds_the_whole_picture(db, http):
    await project(summary="Grow things.", repos=[REPO], plan="garden-walks")
    await projects.update_project("garden", latest_update="Beds are dug.")
    ws = await step(summary="Get to the pond.")
    await card(db, ws, "Dig the bed", status="done", decided_at=datetime.now(UTC))
    own = await card(
        db,
        ws,
        "Hang the gate",
        summary="A gate by the path.",
        why="Keeps the dog in.",
        note="Oak.",
        plan_id=await walks(),
        plan_section="gate",
        plan_version=1,
    )
    got = await start(http, card=own, session="walk-1", branch="feature/gate")

    assert set(got) == ANSWER
    assert (got["taken"], got["not_taken"], got["held_by"]) == (True, None, None)
    assert (got["waits"], got["comments"]) == ([], [])
    shown = (await http.get("/board/projects/garden")).json()
    assert got["project"] == {
        "slug": "garden",
        "title": "Garden",
        "state": "active",
        "tier": "active",
        "summary": "Grow things.",
        "repos": [REPO],
        "lines": got["project"]["lines"],
        "latest_update": "Beds are dug.",
        "latest_update_at": got["project"]["latest_update_at"],
    }
    assert set(got["project"]["lines"]) == {"group", "landed", "half", "next"}
    assert moment(got["project"]["latest_update_at"]) == moment(shown["latest_update_at"])
    assert got["step"] == {
        "id": ws,
        "title": "A first walk",
        "summary": "Get to the pond.",
        "done": 1,
        "total": 2,
    }
    assert got["plan"] == {
        "slug": "garden-walks",
        "title": "The next walks",
        "state": "active",
        "version": 1,
        "section": {"id": "gate", "title": "The gate", "text": "Hang it."},
        "sections": SECTIONS,
    }
    assert set(got["card"]) == {
        "id",
        "title",
        "summary",
        "why",
        "note",
        "stage",
        "next",
        "branch",
        "pr",
        "part",
        "suggested_branch",
        "plan_approval",
    }
    expected = {
        "id": own,
        "title": "Hang the gate",
        "summary": "A gate by the path.",
        "why": "Keeps the dog in.",
        "note": "Oak.",
        "branch": "feature/gate",
        "pr": None,
        "part": None,
        "suggested_branch": autolink.suggested_branch(key(own), "Hang the gate"),
        "plan_approval": None,
    }
    assert {k: got["card"][k] for k in expected} == expected
    assert got["card"]["stage"] in ("next", "doing")
    row = await stored(db, own)
    assert (row["session_label"], row["session_branch"]) == ("walk-1", "feature/gate")


async def test_a_take_with_no_label_or_branch_names_them(db, http):
    _, own = await garden(db)
    got = await start(http, card=own)
    suggested = autolink.suggested_branch(key(own), "Hang the gate")
    assert got["taken"] is True
    assert got["card"]["branch"] == suggested
    row = await stored(db, own)
    assert (row["session_label"], row["session_branch"]) == ("Claude session", suggested)


@pytest.mark.parametrize(
    ("sent", "kept"), [({}, "feature/old"), ({"branch": "feature/new"}, "feature/new")]
)
async def test_a_take_keeps_the_cards_branch_unless_given_one(db, http, sent, kept):
    ws, _ = await garden(db)
    own = await card(db, ws, "Fill the pond", session_branch="feature/old")
    got = await start(http, card=own, **sent)
    assert got["taken"] is True
    assert (await stored(db, own))["session_branch"] == kept


async def test_an_approved_card_says_who_approved_it(db, http):
    ws, _ = await garden(db)
    own = await approved(db, ws, "Fill the pond")
    got = await start(http, card=own)
    assert got["card"]["plan_approval"]["by"] == "pryce"


async def test_an_unapproved_plan_does_not_stop_a_take(db, http):
    _, own = await garden(db)
    got = await start(http, card=own)
    assert (got["taken"], got["not_taken"]) == (True, None)
    assert "approv" in got["card"]["next"].lower()


async def test_a_card_with_a_pr_shows_it(db, http):
    ws, _ = await garden(db)
    own = await card(db, ws, "Fill the pond", pr_repo=REPO, pr_number=7)
    got = await start(http, card=own)
    assert got["card"]["pr"]["number"] == 7


@pytest.mark.parametrize("named", [{"project": "garden"}, {"repo": REPO}])
async def test_only_a_named_card_is_taken(db, http, named):
    _, own = await garden(db)
    before = await stored(db, own)
    got = await start(http, **named)
    assert set(got) == ANSWER
    assert got["project"]["slug"] == "garden"
    shown = (await http.get("/board/projects/garden")).json()
    assert got["project"]["lines"] == shown["lines"]
    assert (got["card"], got["taken"], got["not_taken"], got["held_by"]) == (
        None,
        False,
        None,
        None,
    )
    assert await stored(db, own) == before


async def test_take_false_reads_the_card_and_changes_nothing(db, http):
    _, own = await garden(db)
    before = await stored(db, own)
    got = await start(http, card=own, session="walk-1", take=False)
    assert (got["card"]["id"], got["taken"]) == (own, False)
    assert await stored(db, own) == before


@pytest.mark.parametrize(
    "cols",
    [{"status": "done"}, {"status": "dismissed"}, {"status": "parked"}],
    ids=["done", "dismissed", "parked"],
)
async def test_a_closed_card_is_not_taken(db, http, cols):
    ws, _ = await garden(db)
    own = await card(db, ws, "Fill the pond", **cols)
    before = await stored(db, own)
    got = await start(http, card=own, session="walk-1")
    assert got["taken"] is False
    assert isinstance(got["not_taken"], str) and got["not_taken"]
    assert got["project"]["slug"] == "garden"
    assert await stored(db, own) == before


async def test_a_card_in_the_inbox_is_not_taken(db, http):
    await project()
    own = await card(db, None, "Maybe a bench")
    before = await stored(db, own)
    got = await start(http, card=own, project="garden")
    assert got["taken"] is False
    assert isinstance(got["not_taken"], str) and got["not_taken"]
    assert await stored(db, own) == before


async def test_take_over_does_not_reopen_a_done_card(db, http):
    ws, _ = await garden(db)
    own = await card(db, ws, "Fill the pond", status="done")
    before = await stored(db, own)
    got = await start(http, card=own, take_over=True)
    assert got["taken"] is False
    assert await stored(db, own) == before


async def taken_by_walk_one(http, db) -> str:
    _, own = await garden(db)
    first = await start(http, card=own, session="walk-1", branch="feature/walk-1")
    assert first["taken"] is True
    return own


SECOND = {"session": "walk-2", "branch": "feature/walk-2"}


@pytest.mark.parametrize("minutes", [0, 29])
async def test_a_card_labelled_in_the_last_30_minutes_is_held(db, http, minutes):
    own = await taken_by_walk_one(http, db)
    if minutes:
        await age(db, own, minutes=minutes)
    before = await stored(db, own)
    got = await start(http, card=own, **SECOND)
    assert got["taken"] is False
    assert isinstance(got["not_taken"], str) and got["not_taken"]
    assert set(got["held_by"]) == {"session", "status", "last_heard_at", "branch"}
    assert (got["held_by"]["session"], got["held_by"]["branch"]) == ("walk-1", "feature/walk-1")
    assert got["card"]["branch"] == "feature/walk-1"
    assert await stored(db, own) == before


async def test_a_label_older_than_30_minutes_holds_nothing(db, http):
    own = await taken_by_walk_one(http, db)
    await age(db, own, minutes=31)
    got = await start(http, card=own, **SECOND)
    assert (got["taken"], got["not_taken"]) == (True, None)
    assert (await stored(db, own))["session_label"] == "walk-2"


@pytest.mark.parametrize(
    ("mine", "label"),
    [
        ({"session": "walk-1", "branch": "feature/walk-2"}, "walk-1"),
        ({"branch": "feature/walk-1"}, "Claude session"),
    ],
    ids=["same label", "no label, same branch"],
)
async def test_the_holder_takes_its_own_card_again(db, http, mine, label):
    own = await taken_by_walk_one(http, db)
    got = await start(http, card=own, **mine)
    assert (got["taken"], got["not_taken"]) == (True, None)
    row = await stored(db, own)
    assert (row["session_label"], row["session_branch"]) == (label, mine["branch"])


async def test_the_same_branch_under_another_label_is_held(db, http):
    own = await taken_by_walk_one(http, db)
    before = await stored(db, own)
    got = await start(http, card=own, session="walk-2", branch="feature/walk-1")
    assert got["taken"] is False and got["not_taken"]
    assert got["held_by"]["session"] == "walk-1"
    assert await stored(db, own) == before


async def test_a_caller_naming_nothing_is_held_off_by_its_own_take(db, http):
    _, own = await garden(db)
    assert (await start(http, card=own))["taken"] is True
    got = await start(http, card=own)
    assert got["taken"] is False and got["not_taken"]


TRUNKS = ["main", "master"]


@pytest.mark.parametrize("reporting", [False, True], ids=["labelled card", "reporting session"])
@pytest.mark.parametrize("trunk", TRUNKS)
async def test_a_trunk_branch_identifies_no_session(db, http, trunk, reporting):
    ws, _ = await garden(db)
    held = {} if reporting else {"session_label": "walk-1", "session_branch": trunk}
    own = await card(db, ws, "Fill the pond", **held)
    if reporting:
        await report(db, card_id=own, branch=trunk)
    before = await stored(db, own)
    got = await start(http, card=own, branch=trunk)
    assert got["taken"] is False and got["held_by"]
    assert await stored(db, own) == before


@pytest.mark.parametrize("had", [None, "feature/old"], ids=["no branch yet", "has a branch"])
@pytest.mark.parametrize("trunk", TRUNKS)
async def test_a_trunk_branch_is_never_stored_as_the_cards(db, http, trunk, had):
    ws, _ = await garden(db)
    own = await card(db, ws, "Fill the pond", session_branch=had)
    got = await start(http, card=own, session="walk-1", branch=trunk)
    kept = had or autolink.suggested_branch(key(own), "Fill the pond")
    assert got["taken"] is True
    assert got["card"]["branch"] == kept
    assert (await stored(db, own))["session_branch"] == kept


async def test_take_over_takes_a_held_card(db, http):
    own = await taken_by_walk_one(http, db)
    got = await start(http, card=own, take_over=True, **SECOND)
    assert (got["taken"], got["not_taken"]) == (True, None)
    row = await stored(db, own)
    assert (row["session_label"], row["session_branch"]) == ("walk-2", "feature/walk-2")


async def test_a_running_session_holds_its_card_however_old_the_label(db, http):
    ws, _ = await garden(db)
    own = await card(db, ws, "Fill the pond", session_label="walk-1")
    await age(db, own, hours=2)
    await report(db, card_id=own, branch="feature/theirs")
    before = await stored(db, own)
    got = await start(http, card=own, **SECOND)
    assert got["taken"] is False and got["not_taken"]
    assert got["held_by"]["status"] == "running"
    assert got["held_by"]["last_heard_at"]
    assert await stored(db, own) == before


async def test_a_running_session_with_no_label_holds_its_card(db, http):
    _, own = await garden(db)
    await report(db, card_id=own, branch="feature/theirs")
    got = await start(http, card=own, **SECOND)
    assert got["taken"] is False and got["not_taken"]
    assert got["held_by"]["session"].startswith("abcdef12")
    assert (await stored(db, own))["session_label"] is None


async def test_a_session_on_the_cards_branch_holds_it(db, http):
    ws, _ = await garden(db)
    own = await card(db, ws, "Fill the pond", session_branch="feature/theirs")
    await report(db, branch="feature/theirs")
    got = await start(http, card=own, **SECOND)
    assert got["taken"] is False and got["held_by"]


async def test_a_session_waiting_for_an_answer_holds_its_card(db, http):
    _, own = await garden(db)
    await report(db, card_id=own, state="idle", question="Oak or pine?")
    got = await start(http, card=own, **SECOND)
    assert got["taken"] is False and got["held_by"]


@pytest.mark.parametrize(
    "gone",
    [{"state": "ended"}, {"silent": timedelta(hours=2)}],
    ids=["ended", "not heard from"],
)
async def test_a_session_that_is_gone_holds_nothing(db, http, gone):
    _, own = await garden(db)
    await report(db, card_id=own, **gone)
    got = await start(http, card=own, **SECOND)
    assert (got["taken"], got["not_taken"]) == (True, None)


@pytest.mark.parametrize(
    ("label", "mine"),
    [(None, {"branch": "feature/walk-2"}), (None, SECOND), ("walk-2", SECOND)],
    ids=["no label anywhere", "a labelled caller", "the callers label on the card"],
)
async def test_a_session_reported_on_the_callers_branch_is_the_caller(db, http, label, mine):
    ws, _ = await garden(db)
    own = await card(db, ws, "Fill the pond", session_label=label)
    await report(db, card_id=own, branch="feature/walk-2")
    got = await start(http, card=own, **mine)
    assert (got["taken"], got["not_taken"]) == (True, None)


@pytest.mark.parametrize(
    ("label", "branch", "minutes"),
    [("walk-1", "feature/walk-2", 0), ("walk-1", "feature/walk-2", 31), (None, "main", 0)],
    ids=["another sessions label", "another sessions old label", "main"],
)
async def test_a_session_reported_on_that_branch_still_holds(db, http, label, branch, minutes):
    ws, _ = await garden(db)
    own = await card(db, ws, "Fill the pond", session_label=label)
    await age(db, own, minutes=minutes)
    await report(db, card_id=own, branch=branch)
    before = await stored(db, own)
    got = await start(http, card=own, session="walk-2", branch=branch)
    assert got["taken"] is False and got["held_by"]
    assert await stored(db, own) == before


@pytest.mark.parametrize(
    "calls",
    [
        [
            {"session": "walk-a", "branch": "feature/shared"},
            {"session": "walk-b", "branch": "feature/shared"},
        ],
        [{"branch": "main"}, {"branch": "main"}],
    ],
    ids=["one branch, two labels", "main, no label"],
)
async def test_two_starts_the_update_must_tell_apart_take_once(db, http, calls):
    ws, _ = await garden(db)
    for n in range(8):
        own = await card(db, ws, f"Plant row {n}")
        both = await asyncio.gather(*(start(http, card=own, **sent) for sent in calls))
        assert sorted(got["taken"] for got in both) == [False, True]


async def test_two_starts_at_once_give_the_card_to_exactly_one(db, http):
    ws, _ = await garden(db)
    for n in range(8):
        own = await card(db, ws, f"Plant row {n}")
        names = ("walk-a", "walk-b")
        both = await asyncio.gather(
            *(start(http, card=own, session=s, branch=f"feature/{s}") for s in names)
        )
        assert sorted(got["taken"] for got in both) == [False, True]
        [winner] = [s for s, got in zip(names, both, strict=True) if got["taken"]]
        [lost] = [got for got in both if not got["taken"]]
        assert lost["not_taken"] and lost["held_by"]["session"] == winner
        row = await stored(db, own)
        assert (row["session_label"], row["session_branch"]) == (winner, f"feature/{winner}")


async def test_the_cards_step_names_the_project_over_the_slug_and_the_repo(db, http):
    _, own = await garden(db)
    await project("orchard", repos=["someone/orchard"])
    got = await start(http, card=own, project="orchard", repo="someone/orchard")
    assert got["project"]["slug"] == "garden"


async def test_a_slug_names_the_project_over_the_repo(db, http):
    await project(repos=[REPO])
    await project("orchard", repos=[REPO])
    got = await start(http, project="orchard", repo=REPO)
    assert got["project"]["slug"] == "orchard"


async def test_a_repo_with_several_projects_lists_them_and_nothing_else(db, http):
    for slug in ("garden", "orchard"):
        await project(slug, repos=[REPO])
    got = await start(http, repo=REPO)
    assert set(got) == {"projects"}
    listed = (await http.get("/board/projects")).json()["projects"]
    assert sorted(got["projects"], key=lambda p: p["slug"]) == [
        {"slug": p["slug"], "title": p["title"], "lines": p["lines"]}
        for p in sorted(listed, key=lambda p: p["slug"])
    ]


async def test_a_card_picks_among_a_repos_projects(db, http):
    _, own = await garden(db)
    await project("orchard", repos=[REPO])
    got = await start(http, card=own, repo=REPO)
    assert (got["project"]["slug"], got["taken"]) == ("garden", True)


async def test_a_stepless_card_in_a_shared_repo_is_told_to_name_the_project(db, http):
    for slug in ("garden", "orchard"):
        await project(slug, repos=[REPO])
    own = await card(db, None, "Maybe a bench", rank=1)
    before = await stored(db, own)
    got = await start(http, card=own, repo=REPO, session="walk-1")
    assert set(got) == {"projects", "taken", "not_taken"}
    assert {p["slug"] for p in got["projects"]} == {"garden", "orchard"}
    assert got["taken"] is False
    assert "project" in got["not_taken"].lower()
    assert await stored(db, own) == before


async def test_only_active_projects_answer_for_a_repo(db, http):
    await project(repos=[REPO])
    await project("shelved", repos=[REPO], state="paused")
    await project("finished", repos=[REPO], state="done")
    got = await start(http, repo=REPO)
    assert got["project"]["slug"] == "garden"


@pytest.mark.parametrize(
    "named",
    [
        {"project": "nowhere"},
        {"repo": "someone/nowhere"},
        {"repo": "someone/shelved"},
        {"card": "item:00000000-0000-4000-8000-000000000000"},
    ],
    ids=["project", "repo", "paused repo", "card"],
)
async def test_what_nothing_matches_is_a_404_that_says_so(db, http, named):
    await project("shelved", repos=["someone/shelved"], state="paused")
    response = await http.post("/work/start", json=named)
    assert response.status_code == 404
    assert response.json()["detail"] not in ("", "Not Found")


async def test_without_a_card_the_step_is_the_current_one(db, http):
    await project()
    await step(title="Done walk", state="done")
    second = await step(title="Second walk")
    await card(db, second, "Fill the pond", status="done", decided_at=datetime.now(UTC))
    await card(db, second, "Hang the gate")
    got = await start(http, project="garden")
    assert got["step"] == {
        "id": second,
        "title": "Second walk",
        "summary": "",
        "done": 1,
        "total": 2,
    }


async def test_a_cards_own_step_wins_over_the_current_one(db, http):
    await project()
    first = await step()
    await card(db, first, "Hang the gate", session_label="walk-1")
    later = await step(title="A later walk")
    own = await card(db, later, "Fill the pond")
    got = await start(http, card=own)
    assert got["step"]["id"] == later


async def test_a_project_with_no_steps_or_plan_has_neither(db, http):
    await project()
    got = await start(http, project="garden")
    assert (got["step"], got["plan"], got["ready"], got["needs_yes"]) == (None, None, [], [])


@pytest.mark.parametrize("with_card", [False, True], ids=["no card", "card without a plan"])
async def test_without_a_card_plan_the_projects_plan_is_given(db, http, with_card):
    await project(plan="garden-walks")
    ws = await step()
    own = await card(db, ws, "Hang the gate")
    await walks()
    named = {"card": own} if with_card else {"project": "garden"}
    got = await start(http, **named)
    assert (got["plan"]["slug"], got["plan"]["section"]) == ("garden-walks", None)
    assert got["plan"]["sections"] == SECTIONS


async def test_the_cards_plan_is_given_over_the_projects(db, http):
    await project(plan="garden-walks")
    ws = await step()
    await walks()
    theirs = await walks("pond-walks")
    own = await card(db, ws, "Fill the pond", plan_id=theirs, plan_version=1)
    got = await start(http, card=own)
    assert (got["plan"]["slug"], got["plan"]["section"]) == ("pond-walks", None)


async def test_the_plan_is_read_at_its_current_version(db, http):
    ws, _ = await garden(db)
    plan = await walks()
    own = await card(db, ws, "Fill the pond", plan_id=plan, plan_section="pond", plan_version=1)
    await plans.save(
        "garden-walks",
        body=BODY.replace("Fill it.", "Fill it slowly."),
        author="pryce",
        reason="slower",
    )
    got = await start(http, card=own)
    assert got["plan"]["version"] == 2
    assert got["plan"]["section"]["text"] == "Fill it slowly."


async def test_ready_and_needs_yes_split_the_projects_next_cards(db, http):
    ws, waiting = await garden(db)
    later = await step(title="A later walk")
    ready = await approved(db, ws, "Fill the pond", short="Pond", short_for="Fill the pond")
    ready_later = await approved(db, later, "Lay the path")
    changed = await approved(db, ws, "Paint the fence", plan_approved_section="gate")
    await approved(db, ws, "Dig the bed", status="done")
    await approved(db, ws, "Build the shed", status="parked")
    await approved(db, ws, "Buy a gnome", status="dismissed")
    await approved(db, ws, "Mow the lawn", session_label="walk-1")
    await project("orchard")
    await approved(db, await step("orchard"), "Prune the trees")
    got = await start(http, project="garden")

    by_id = {row["id"]: row for row in got["ready"]}
    assert set(by_id) == {ready, ready_later}
    assert {row["id"] for row in got["needs_yes"]} == {waiting, changed}
    for row in got["ready"] + got["needs_yes"]:
        assert set(row) == {"id", "title", "short", "step"}
    assert (by_id[ready]["title"], by_id[ready]["short"]) == ("Fill the pond", "Pond")
    assert by_id[ready]["step"] in (ws, "A first walk")
    assert by_id[ready_later]["step"] in (later, "A later walk")
    assert by_id[ready_later]["short"] is None


async def test_ready_and_needs_yes_hold_at_most_five(db, http):
    await project()
    ws = await step()
    ready = {await approved(db, ws, f"Plant row {n}") for n in range(6)}
    waiting = {await card(db, ws, f"Weed row {n}") for n in range(6)}
    got = await start(http, project="garden")
    assert len(got["ready"]) == 5 and {r["id"] for r in got["ready"]} <= ready
    assert len(got["needs_yes"]) == 5 and {r["id"] for r in got["needs_yes"]} <= waiting


async def linked(db, ws: str, title: str = "Fill the pond", **cols) -> str:
    base = {"session_label": "walk-1", "session_branch": "feature/walk-1"}
    return await card(db, ws, title, **base | cols)


async def test_shipped_closes_the_card(db, http):
    ws, _ = await garden(db)
    own = await linked(db, ws)
    response = await finish(http, own, "shipped")
    assert response.status_code == 200, response.text
    got = response.json()
    assert set(got) == {"card", "project", "replaced", "result"}
    assert set(got["card"]) == {"id", "title", "stage", "next"}
    assert (got["card"]["id"], got["card"]["title"]) == (own, "Fill the pond")
    assert got["card"]["stage"] == "done"
    assert got["replaced"] is None
    row = await stored(db, own)
    assert row["status"] == "done" and row["decided_at"] is not None


async def test_a_shipped_card_gives_up_its_rank(db, http):
    ws, _ = await garden(db)
    top = await card(db, ws, "First", rank=1)
    second = await card(db, ws, "Second", rank=2)
    assert (await finish(http, top, "shipped")).status_code == 200
    assert (await stored(db, second))["rank"] == 1


async def test_renumbering_does_not_renew_a_labels_30_minutes(db, http):
    ws, _ = await garden(db)
    top = await card(db, ws, "First", rank=1)
    held = await linked(db, ws, rank=2)
    await age(db, held, minutes=31)
    before = (await stored(db, held))["updated_at"]
    assert (await finish(http, top, "shipped")).status_code == 200
    row = await stored(db, held)
    assert (row["rank"], row["updated_at"]) == (1, before)
    assert (await start(http, card=held, **SECOND))["taken"] is True


NEEDS = {
    "shipped": {},
    "in_review": {"pr": f"{REPO}#7"},
    "paused": {"note": "At the hinge."},
    "dropped": {"note": "No dog."},
}


async def refused(db, http, card_id: str, outcome: str, **sent) -> None:
    """A finish that answers 409 with a reason and writes nothing."""
    await projects.update_project("garden", latest_update="Beds are dug.")
    before = await stored(db, card_id), await stored_project(db)
    response = await finish(
        http, card_id, outcome, project_note="Gate is up.", **NEEDS[outcome], **sent
    )
    assert response.status_code == 409, response.text
    assert isinstance(response.json()["detail"], str) and response.json()["detail"]
    assert (await stored(db, card_id), await stored_project(db)) == before


@pytest.mark.parametrize("minutes", [0, 31], ids=["fresh label", "old label"])
@pytest.mark.parametrize("outcome", ["paused", "in_review"])
async def test_another_sessions_card_is_not_paused_or_sent_to_review(db, http, outcome, minutes):
    ws, _ = await garden(db)
    own = await linked(db, ws)
    await age(db, own, minutes=minutes)
    await refused(db, http, own, outcome, session="walk-2")


@pytest.mark.parametrize(
    ("outcome", "label", "sent"),
    [
        ("paused", "walk-1", {"session": "walk-1"}),
        ("in_review", "walk-1", {"session": "walk-1"}),
        ("paused", "walk-1", {}),
        ("in_review", "walk-1", {}),
        ("paused", None, {"session": "walk-2"}),
        ("shipped", "walk-1", {"session": "walk-2"}),
        ("dropped", "walk-1", {"session": "walk-2"}),
    ],
)
async def test_the_label_check_refuses_nothing_else(db, http, outcome, label, sent):
    ws, _ = await garden(db)
    own = await card(db, ws, "Fill the pond", session_label=label)
    response = await finish(http, own, outcome, **NEEDS[outcome], **sent)
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("sent", [{}, {"session": "walk-1"}], ids=["no session", "own session"])
@pytest.mark.parametrize("outcome", ["paused", "in_review", "dropped"])
async def test_a_done_card_is_only_finished_as_shipped(db, http, outcome, sent):
    ws, _ = await garden(db)
    own = await linked(db, ws, status="done", decided_at=datetime.now(UTC))
    await refused(db, http, own, outcome, **sent)


async def test_shipping_a_done_card_writes_the_project_note_and_nothing_else(db, http):
    ws, _ = await garden(db)
    await projects.update_project("garden", latest_update="Beds are dug.")
    own = await linked(db, ws, status="done", note="Oak.", decided_at=datetime.now(UTC))
    before = await stored(db, own)
    response = await finish(
        http,
        own,
        "shipped",
        session="walk-2",
        pr=f"{REPO}#7",
        note="Again.",
        project_note="Gate is up.",
    )
    assert response.status_code == 200, response.text
    assert response.json()["replaced"]["text"] == "Beds are dug."
    assert (await stored_project(db))["latest_update"] == "Gate is up."
    assert await stored(db, own) == before


async def test_a_drop_racing_a_ship_never_leaves_the_card_dismissed(db, http):
    ws, _ = await garden(db)
    for n in range(8):
        own = await linked(db, ws, f"Row {n}")
        outcomes = ["shipped", "dropped"] if n % 2 else ["dropped", "shipped"]
        both = await asyncio.gather(*(finish(http, own, o, **NEEDS[o]) for o in outcomes))
        codes = {o: r.status_code for o, r in zip(outcomes, both, strict=True)}
        assert codes["shipped"] == 200 and codes["dropped"] in (200, 409)
        assert (await stored(db, own))["status"] == "done"


@pytest.mark.parametrize("outcome", ["paused", "dropped"])
@pytest.mark.parametrize(
    ("old", "kept"),
    [(None, "Stopped at the hinge."), ("Oak.", "Oak.\nStopped at the hinge.")],
    ids=["first note", "after the old one"],
)
async def test_a_finish_note_is_added_to_the_cards(db, http, outcome, old, kept):
    ws, _ = await garden(db)
    own = await linked(db, ws, note=old)
    response = await finish(http, own, outcome, note="Stopped at the hinge.")
    assert response.status_code == 200, response.text
    assert (await stored(db, own))["note"] == kept


async def test_a_long_card_note_is_cut_from_its_oldest_end(db, http):
    ws, _ = await garden(db)
    old, new = "a" * 100 + "b" * 3890, "c" * 100
    own = await linked(db, ws, note=old)
    assert (await finish(http, own, "paused", note=new)).status_code == 200
    assert (await stored(db, own))["note"] == f"{old}\n{new}"[-4000:]


@pytest.mark.parametrize("pr", [f"{REPO}#7", f"https://github.com/{REPO}/pull/7"])
async def test_in_review_links_the_pr(db, http, pr):
    ws, _ = await garden(db)
    own = await linked(db, ws)
    response = await finish(http, own, "in_review", pr=pr)
    assert response.status_code == 200, response.text
    assert response.json()["card"]["stage"] == "doing"
    row = await stored(db, own)
    assert (row["status"], row["pr_repo"], row["pr_number"]) == ("new", REPO, 7)


async def test_paused_drops_the_session_keeps_the_pr_and_says_where_it_stopped(db, http):
    ws, _ = await garden(db)
    own = await linked(db, ws, pr_repo=REPO, pr_number=7)
    response = await finish(http, own, "paused", note="Stopped at the hinge.")
    assert response.status_code == 200, response.text
    row = await stored(db, own)
    assert (row["session_label"], row["session_branch"]) == (None, None)
    assert (row["status"], row["pr_repo"], row["pr_number"]) == ("new", REPO, 7)
    assert "Stopped at the hinge." in row["note"]


async def test_a_paused_card_is_free_for_the_next_session(db, http):
    own = await taken_by_walk_one(http, db)
    assert (await finish(http, own, "paused", note="At the hinge.")).status_code == 200
    got = await start(http, card=own, **SECOND)
    assert (got["taken"], got["not_taken"]) == (True, None)


async def test_dropped_dismisses_the_card_with_its_reason(db, http):
    ws, _ = await garden(db)
    own = await linked(db, ws)
    response = await finish(http, own, "dropped", note="No dog any more.")
    assert response.status_code == 200, response.text
    row = await stored(db, own)
    assert row["status"] == "dismissed"
    assert "No dog any more." in row["note"]


@pytest.mark.parametrize(
    ("outcome", "sent"),
    [
        ("in_review", {}),
        ("in_review", {"pr": "garden#7"}),
        ("paused", {}),
        ("dropped", {}),
    ],
    ids=["review without pr", "review with a bad pr", "pause without note", "drop without note"],
)
async def test_an_outcome_missing_what_it_needs_changes_nothing(db, http, outcome, sent):
    ws, _ = await garden(db)
    await projects.update_project("garden", latest_update="Beds are dug.")
    own = await linked(db, ws)
    before = await stored(db, own), await stored_project(db)
    response = await finish(http, own, outcome, project_note="Gate is up.", **sent)
    assert response.status_code == 422
    assert (await stored(db, own), await stored_project(db)) == before


async def test_finishing_a_card_nobody_filed_is_404(db, http):
    response = await finish(http, "item:00000000-0000-4000-8000-000000000000", "shipped")
    assert response.status_code == 404
    assert response.json()["detail"] != "Not Found"


async def test_a_card_with_no_project_finishes_with_none(db, http):
    own = await card(db, None, "Maybe a bench")
    response = await finish(http, own, "shipped")
    assert response.status_code == 200, response.text
    assert (response.json()["project"], response.json()["replaced"]) == (None, None)


async def test_a_project_note_replaces_the_old_one_and_hands_it_back(db, http):
    _, own = await garden(db)
    await projects.update_project("garden", latest_update="Beds are dug.")
    read = (await start(http, project="garden"))["project"]
    response = await finish(
        http, own, "shipped", project_note="Gate is up.", note_seen=read["latest_update_at"]
    )
    assert response.status_code == 200, response.text
    got = response.json()
    assert set(got["project"]) == {"slug", "latest_update", "latest_update_at"}
    assert (got["project"]["slug"], got["project"]["latest_update"]) == ("garden", "Gate is up.")
    assert moment(got["project"]["latest_update_at"]) > moment(read["latest_update_at"])
    assert got["replaced"]["text"] == "Beds are dug."
    assert moment(got["replaced"]["at"]) == moment(read["latest_update_at"])
    row = await stored_project(db)
    assert row["latest_update"] == "Gate is up."
    assert row["latest_update_at"] == moment(got["project"]["latest_update_at"])


async def test_a_first_project_note_replaces_nothing(db, http):
    _, own = await garden(db)
    response = await finish(http, own, "shipped", project_note="Gate is up.")
    assert response.status_code == 200, response.text
    assert response.json()["replaced"] is None
    assert (await stored_project(db))["latest_update"] == "Gate is up."


async def stale_note(http) -> str:
    """The `latest_update_at` a caller read before someone else wrote a newer note."""
    await projects.update_project("garden", latest_update="Beds are dug.")
    seen = (await http.get("/board/projects/garden")).json()["latest_update_at"]
    await projects.update_project("garden", latest_update="Someone planted beans.")
    return seen


@pytest.mark.parametrize(
    ("outcome", "sent"),
    [
        ("shipped", {"project_note": "Gate is up."}),
        ("in_review", {"project_note": "Gate is up.", "pr": f"{REPO}#7"}),
        ("paused", {"project_note": "Gate is up.", "note": "At the hinge."}),
        ("dropped", {"project_note": "Gate is up.", "note": "No dog."}),
        ("shipped", {}),
    ],
    ids=["shipped", "in_review", "paused", "dropped", "no project note"],
)
async def test_a_newer_project_note_is_a_409_that_changes_nothing(db, http, outcome, sent):
    ws, _ = await garden(db)
    own = await linked(db, ws, rank=1)
    seen = await stale_note(http)
    before = await stored(db, own), await stored_project(db)
    response = await finish(http, own, outcome, note_seen=seen, **sent)
    assert response.status_code == 409
    assert "Someone planted beans." in response.text
    assert (await stored(db, own), await stored_project(db)) == before


async def test_two_finishes_on_one_read_of_the_note_write_it_once(db, http):
    ws, _ = await garden(db)
    for n in range(4):
        await projects.update_project("garden", latest_update=f"Round {n}.")
        seen = (await http.get("/board/projects/garden")).json()["latest_update_at"]
        cards = [await linked(db, ws, f"Row {n}{side}") for side in "ab"]
        both = await asyncio.gather(
            *(finish(http, c, "shipped", project_note=f"Done {c}.", note_seen=seen) for c in cards)
        )
        assert sorted(r.status_code for r in both) == [200, 409]
        for own, response in zip(cards, both, strict=True):
            won = response.status_code == 200
            assert (await stored(db, own))["status"] == ("done" if won else "new")
            if won:
                assert (await stored_project(db))["latest_update"] == f"Done {own}."


async def patch(http, **body):
    return await http.patch("/board/projects/garden", json=body)


async def test_a_project_patch_hands_back_the_note_it_replaced(db, http):
    await project()
    await projects.update_project("garden", latest_update="Beds are dug.")
    old = await stored_project(db)
    response = await patch(http, latest_update="Gate is up.")
    assert response.status_code == 200, response.text
    got = response.json()
    assert (got["slug"], got["latest_update"]) == ("garden", "Gate is up.")
    assert got["replaced"]["text"] == "Beds are dug."
    assert moment(got["replaced"]["at"]) == old["latest_update_at"]


async def test_a_project_patch_that_read_the_stored_note_goes_through(db, http):
    await project()
    await projects.update_project("garden", latest_update="Beds are dug.")
    seen = (await http.get("/board/projects/garden")).json()["latest_update_at"]
    response = await patch(http, latest_update="Gate is up.", note_seen=seen)
    assert response.status_code == 200, response.text
    assert response.json()["replaced"]["text"] == "Beds are dug."
    assert (await stored_project(db))["latest_update"] == "Gate is up."


@pytest.mark.parametrize(
    "sent",
    [{"latest_update": "Gate is up.", "title": "Allotment"}, {"title": "Allotment"}],
    ids=["note and title", "title alone"],
)
async def test_a_project_patch_on_an_old_note_is_a_409_that_changes_nothing(db, http, sent):
    await project()
    seen = await stale_note(http)
    before = await stored_project(db)
    response = await patch(http, note_seen=seen, **sent)
    assert response.status_code == 409
    assert "Someone planted beans." in response.text
    assert await stored_project(db) == before


async def test_two_patches_on_one_read_of_the_note_write_it_once(db, http):
    await project()
    for n in range(6):
        await projects.update_project("garden", latest_update=f"Round {n}.")
        seen = (await http.get("/board/projects/garden")).json()["latest_update_at"]
        both = await asyncio.gather(
            *(patch(http, latest_update=f"{n}{side}", note_seen=seen) for side in "ab")
        )
        assert sorted(r.status_code for r in both) == [200, 409]
        [won] = [r for r in both if r.status_code == 200]
        assert (await stored_project(db))["latest_update"] == won.json()["latest_update"]


async def test_a_patch_that_leaves_the_note_replaces_nothing(db, http):
    await project()
    await projects.update_project("garden", latest_update="Beds are dug.")
    response = await patch(http, title="Allotment")
    assert response.status_code == 200, response.text
    assert response.json().get("replaced") is None
