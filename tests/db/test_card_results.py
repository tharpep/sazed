"""Card results on Postgres: migration 068, finish, pictures and what the reads show."""

import asyncio
import json
import re
import uuid
from datetime import UTC, datetime, timedelta

import asyncpg
import httpx
import pytest

from app.config import settings
from app.main import app
from app.migrations import run_migrations
from tests.db.test_work import REPO, card, finish, key, project, step, stored

_CLEAR = (
    "DELETE FROM card_events",
    "DELETE FROM agent_session_events",
    "DELETE FROM agent_sessions",
    "DELETE FROM pr_snapshots",
    "DELETE FROM backlog_items",
    "DELETE FROM jobs",
    "DELETE FROM projects",
)

CHANGED = "The gate now latches on its own."
CHECKS = ["Push the gate shut.", "Pull it and watch it hold."]
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 8
WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"\x00" * 8
PR_URL = f"https://github.com/{REPO}/pull/12"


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


async def gate(db, title: str = "Hang the gate", **cols) -> str:
    """A triaged card on no step, as `item:<uuid>`."""
    return await card(db, None, title, **{"status": "approved"} | cols)


async def done(http, card_id: str, outcome: str = "shipped", **body) -> dict:
    response = await finish(http, card_id, outcome, **body)
    assert response.status_code == 200, response.text
    return response.json()


async def row(db, card_id: str) -> dict | None:
    found = await db.fetchrow("SELECT * FROM card_results WHERE item_id = $1", key(card_id))
    return None if found is None else dict(found) | {"checks": json.loads(found["checks"])}


async def one(http, card_id: str) -> dict:
    response = await http.get(f"/board/{card_id}")
    assert response.status_code == 200, response.text
    return response.json()


async def put(http, card_id: str, when: str, content: bytes, media_type: str = "text/plain"):
    return await http.put(
        f"/work/{card_id}/pictures/{when}",
        content=content,
        headers={"Content-Type": media_type},
    )


async def pictured(http, card_id: str, when: str, content: bytes) -> dict:
    response = await put(http, card_id, when, content)
    assert response.status_code == 200, response.text
    return response.json()


def moment(value: str) -> datetime:
    return datetime.fromisoformat(value)


def version(path: str, card_id: str, when: str) -> int:
    found = re.fullmatch(rf"/work/{key(card_id)}/pictures/{when}\?v=(\d+)", path)
    assert found, path
    return int(found[1])


async def test_migration_068_makes_the_table_and_applies_twice(db, database_dsn):
    found = await db.fetch(
        "SELECT column_name, data_type, is_nullable FROM information_schema.columns"
        " WHERE table_name = 'card_results'"
    )
    assert {r["column_name"]: (r["data_type"], r["is_nullable"]) for r in found} == {
        "item_id": ("uuid", "NO"),
        "changed": ("text", "YES"),
        "checks": ("jsonb", "NO"),
        "before": ("bytea", "YES"),
        "after": ("bytea", "YES"),
        "written_at": ("timestamp with time zone", "YES"),
        "updated_at": ("timestamp with time zone", "NO"),
    }

    await db.execute("DELETE FROM schema_migrations WHERE version = 68")
    try:
        await run_migrations(database_dsn)
    except asyncpg.PostgresError as exc:
        raise AssertionError("migration 068 is not safe to run twice") from exc


async def test_a_result_goes_with_its_card(db, http):
    found = await gate(db)
    await done(http, found, changed=CHANGED)

    await db.execute("DELETE FROM backlog_items WHERE id = $1", key(found))

    assert await db.fetchval("SELECT COUNT(*) FROM card_results") == 0


async def test_a_finish_with_changed_writes_the_result_and_answers_it(db, http):
    found = await gate(db)

    got = await done(http, found, changed=CHANGED, checks=CHECKS)

    saved = await row(db, found)
    assert (saved["changed"], saved["checks"]) == (CHANGED, CHECKS)
    assert (saved["before"], saved["after"]) == (None, None)
    result = got["result"]
    assert result == {
        "changed": CHANGED,
        "checks": CHECKS,
        "before": None,
        "after": None,
        "at": result["at"],
    }
    assert moment(result["at"]) == saved["updated_at"]
    assert (await one(http, found))["result"] == result


async def test_a_card_with_no_result_answers_null(db, http):
    found = await gate(db)

    assert (await one(http, found))["result"] is None
    got = await done(http, found)

    assert got["result"] is None
    assert await row(db, found) is None
    assert (await one(http, found))["result"] is None


@pytest.mark.parametrize(
    ("second", "checks"),
    [
        pytest.param({"changed": "The gate shuts quietly."}, [], id="no-checks"),
        pytest.param(
            {"changed": "The gate shuts quietly.", "checks": ["Listen."]}, ["Listen."], id="checks"
        ),
    ],
)
async def test_a_later_changed_replaces_the_result(db, http, second, checks):
    found = await gate(db)
    first = await done(http, found, "in_review", pr=PR_URL, changed=CHANGED, checks=CHECKS)

    got = await done(http, found, **second)

    saved = await row(db, found)
    assert (saved["changed"], saved["checks"]) == (second["changed"], checks)
    assert (got["result"]["changed"], got["result"]["checks"]) == (second["changed"], checks)
    assert moment(got["result"]["at"]) > moment(first["result"]["at"])


@pytest.mark.parametrize(
    "second",
    [
        pytest.param({}, id="absent"),
        pytest.param({"changed": None, "checks": None}, id="null"),
        pytest.param({"changed": "  \n "}, id="blank"),
    ],
)
async def test_a_finish_without_changed_leaves_the_result_as_it_is(db, http, second):
    found = await gate(db)
    first = await done(http, found, "in_review", pr=PR_URL, changed=CHANGED, checks=CHECKS)
    before = await row(db, found)

    got = await done(http, found, **second)

    assert await row(db, found) == before
    assert got["result"] == first["result"]


@pytest.mark.parametrize("outcome", ["paused", "dropped"])
async def test_a_blank_changed_is_no_result_on_a_paused_or_dropped_finish(db, http, outcome):
    found = await gate(db)

    got = await done(http, found, outcome, note="Stopped.", changed="   ")

    assert got["result"] is None
    assert await row(db, found) is None


async def test_a_repeated_finish_of_a_done_card_still_writes_its_result(db, http):
    found = await gate(db)
    await done(http, found)
    closed = await stored(db, found)

    got = await done(http, found, note="Said again.", changed=CHANGED, checks=CHECKS)

    assert got["result"]["changed"] == CHANGED
    assert (await row(db, found))["checks"] == CHECKS
    after = await stored(db, found)
    assert (after["status"], after["note"]) == (closed["status"], closed["note"])


async def test_a_refused_finish_writes_no_result(db, http):
    found = await gate(db, status="done")

    response = await finish(http, found, "in_review", pr=PR_URL, changed=CHANGED)

    assert response.status_code == 409
    assert await row(db, found) is None


async def test_a_result_that_cannot_be_written_leaves_the_card_unfinished(db, http):
    found = await gate(db)
    await db.execute(
        "CREATE FUNCTION refuse_result() RETURNS trigger LANGUAGE plpgsql AS"
        " $$ BEGIN RAISE EXCEPTION 'no result today'; END $$"
    )
    await db.execute(
        "CREATE TRIGGER refuse_result BEFORE INSERT ON card_results"
        " FOR EACH ROW EXECUTE FUNCTION refuse_result()"
    )
    try:
        with pytest.raises(asyncpg.PostgresError, match="no result today"):
            await finish(http, found, "shipped", changed=CHANGED)
    finally:
        await db.execute("DROP TRIGGER refuse_result ON card_results")
        await db.execute("DROP FUNCTION refuse_result()")

    assert (await stored(db, found))["status"] == "approved"


@pytest.mark.parametrize("prefixed", [True, False], ids=["prefixed", "bare"])
@pytest.mark.parametrize(
    ("picture", "media_type"),
    [(PNG, "image/png"), (JPEG, "image/jpeg"), (WEBP, "image/webp")],
    ids=["png", "jpeg", "webp"],
)
async def test_a_put_stores_the_picture_and_answers_the_result(
    db, http, picture, media_type, prefixed
):
    found = await gate(db)
    named = found if prefixed else str(key(found))

    result = (await put(http, named, "before", picture, "application/x-www-form-urlencoded")).json()

    saved = await row(db, found)
    assert (saved["before"], saved["after"]) == (picture, None)
    assert result == {
        "changed": None,
        "checks": [],
        "before": result["before"],
        "after": None,
        "at": result["at"],
    }
    millis = moment(result["at"]).timestamp() * 1000
    assert abs(version(result["before"], found, "before") - millis) <= 1
    served = await http.get(result["before"])
    assert (served.status_code, served.content) == (200, picture)
    assert served.headers["content-type"] == media_type
    assert (await one(http, found))["result"] == result
    assert (await http.get(f"/work/{named}/pictures/after")).status_code == 404


async def test_the_address_changes_when_the_picture_does(db, http):
    found = await gate(db)
    first = await pictured(http, found, "after", PNG)
    await asyncio.sleep(0.01)

    second = await pictured(http, found, "after", JPEG)

    assert second["after"] != first["after"]
    assert version(second["after"], found, "after") > version(first["after"], found, "after")
    served = await http.get(second["after"])
    assert (served.content, served.headers["content-type"]) == (JPEG, "image/jpeg")


async def test_pictures_and_words_leave_each_other_alone(db, http):
    found = await gate(db)
    await done(http, found, "in_review", pr=PR_URL, changed=CHANGED, checks=CHECKS)
    await pictured(http, found, "before", PNG)
    result = await pictured(http, found, "after", WEBP)

    assert (result["changed"], result["checks"]) == (CHANGED, CHECKS)
    assert result["before"] and result["after"]

    await done(http, found, changed="The gate shuts quietly.")

    saved = await row(db, found)
    assert (saved["before"], saved["after"]) == (PNG, WEBP)


async def test_a_refused_picture_keeps_the_one_already_there(db, http):
    found = await gate(db)
    await pictured(http, found, "before", PNG)
    before = await row(db, found)

    assert (await put(http, found, "before", b"GIF89a", "image/png")).status_code == 415
    assert (await put(http, found, "before", b"")).status_code == 422
    assert (await put(http, found, "before", PNG + b"\x00" * 2_200_000)).status_code == 413

    assert await row(db, found) == before


async def test_a_picture_just_under_2_mb_is_kept(db, http):
    found = await gate(db)
    picture = PNG + b"\x00" * 1_900_000

    await pictured(http, found, "before", picture)

    assert (await row(db, found))["before"] == picture


async def test_a_picture_for_an_unknown_card_is_404(db, http):
    unknown = f"item:{uuid.uuid4()}"

    response = await put(http, unknown, "before", PNG)

    assert response.status_code == 404
    assert response.json()["detail"] != "Not Found"
    assert (await http.get(f"/work/{unknown}/pictures/before")).status_code == 404
    assert await db.fetchval("SELECT COUNT(*) FROM card_results") == 0


async def live_board(http) -> dict:
    response = await http.get("/board/live")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["degraded"] == []
    return payload


async def recent(http) -> list[dict]:
    return (await live_board(http))["recent"]


async def aged(db, card_id: str, **delta) -> None:
    await db.execute(
        "UPDATE card_results SET written_at = $2, updated_at = $2 WHERE item_id = $1",
        key(card_id),
        datetime.now(UTC) - timedelta(**delta),
    )


async def job(db, *, ago: timedelta, parent: uuid.UUID | None = None, pr: bool = True):
    job_id = uuid.uuid4()
    meta = {"pr_url": PR_URL, "pr_number": 12} if pr else {}
    await db.execute(
        "INSERT INTO jobs (id, kind, agent, model, profile, title, prompt, status, requested_by,"
        " params, meta, parent_id, finished_at)"
        " VALUES ($1, 'code_task', 'claude', 'opus', 'code', 'Build it', 'Build.', 'succeeded',"
        " 'console', $2::jsonb, $3::jsonb, $4, $5)",
        job_id,
        json.dumps({"repo": REPO} if pr else {}),
        json.dumps(meta),
        parent,
        datetime.now(UTC) - ago,
    )
    return job_id


async def ended(db, *, card_id: str | None = None, branch: str | None = None) -> str:
    session_id = uuid.uuid4().hex
    then = datetime.now(UTC) - timedelta(hours=1)
    await db.execute(
        "INSERT INTO agent_sessions (session_id, card_id, repo, branch, started_at,"
        " last_heard_at, ended_at, meta_ts, meta_seq, state, state_ts, state_seq)"
        " VALUES ($1, $2, 'garden', $3, $4, $4, $4, $5, 1, 'ended', $5, 1)",
        session_id,
        key(card_id) if card_id else None,
        branch,
        then,
        then.timestamp(),
    )
    return session_id


async def test_a_card_with_a_fresh_result_is_a_recent_row_of_its_own(db, http):
    await project(repos=[REPO])
    found = await card(
        db,
        await step(),
        "Hang the gate",
        status="approved",
        short="The gate holds",
        short_for="Hang the gate",
    )
    result = (await done(http, found, changed=CHANGED, checks=CHECKS))["result"]

    (entry,) = await recent(http)

    assert entry == {
        "kind": "card",
        "id": str(key(found)),
        "title": "Hang the gate",
        "short": "The gate holds",
        "outcome": "done",
        "finished_at": entry["finished_at"],
        "project": "garden",
        "card": str(key(found)),
        "pr": None,
        "result": result,
    }
    assert moment(entry["finished_at"]) == moment(result["at"])


async def test_a_card_row_carries_the_cards_pr_and_pictures(db, http):
    found = await gate(db)
    await done(http, found, "in_review", pr=PR_URL, changed=CHANGED)
    result = await pictured(http, found, "before", PNG)

    (entry,) = await recent(http)

    assert (entry["kind"], entry["card"], entry["project"]) == ("card", str(key(found)), None)
    assert (entry["pr"], entry["result"]) == (PR_URL, result)


async def test_only_a_result_with_changed_from_the_last_day_is_a_card_row(db, http):
    inside, outside = await gate(db, "Dig the bed"), await gate(db, "Fill the pond")
    wordless = await gate(db, "Rake the path")
    for found in (inside, outside):
        await done(http, found, changed=CHANGED)
    await pictured(http, wordless, "before", PNG)
    await aged(db, inside, hours=23)
    await aged(db, outside, hours=25)

    assert [e["id"] for e in await recent(http)] == [str(key(inside))]


async def test_a_late_picture_does_not_make_old_work_new(db, http):
    found = await gate(db)
    await done(http, found, changed=CHANGED)
    await aged(db, found, hours=25)
    result = await pictured(http, found, "after", PNG)

    assert await recent(http) == []
    assert moment(result["at"]) < datetime.now(UTC) - timedelta(hours=24)


async def test_a_dropped_card_is_no_card_row(db, http):
    found = await gate(db)
    await done(http, found, "in_review", pr=PR_URL, changed=CHANGED)
    await done(http, found, "dropped", note="Not needed.")

    assert await recent(http) == []


async def test_a_job_row_carries_its_card_and_no_card_row_repeats_it(db, http):
    first = await job(db, ago=timedelta(hours=2))
    follow_up = await job(db, ago=timedelta(hours=1), parent=first)
    found = await gate(db, job_id=first)
    result = (await done(http, found, changed=CHANGED))["result"]

    rows = await recent(http)

    assert {(e["kind"], e["id"]) for e in rows} == {("job", str(first)), ("job", str(follow_up))}
    for entry in rows:
        assert (entry["card"], entry["pr"], entry["result"]) == (str(key(found)), PR_URL, result)


async def test_a_job_with_no_card_has_null_card_pr_and_result(db, http):
    await job(db, ago=timedelta(hours=1), pr=False)

    (entry,) = await recent(http)

    assert (entry["card"], entry["pr"], entry["result"]) == (None, None, None)


@pytest.mark.parametrize("linked_by", ["card", "branch"])
async def test_a_session_row_carries_the_card_that_titles_it(db, http, linked_by):
    found = await gate(db, session_branch="feature/gate", pr_repo=REPO, pr_number=12)
    if linked_by == "card":
        session_id = await ended(db, card_id=found)
    else:
        session_id = await ended(db, branch="feature/gate")
    result = (await done(http, found, changed=CHANGED))["result"]

    (entry,) = await recent(http)

    assert (entry["kind"], entry["id"], entry["title"]) == ("session", session_id, "Hang the gate")
    assert (entry["card"], entry["pr"], entry["result"]) == (str(key(found)), PR_URL, result)


async def test_a_session_titled_by_no_card_has_null_card_pr_and_result(db, http):
    await ended(db, branch="feature/loose")

    (entry,) = await recent(http)

    assert (entry["card"], entry["pr"], entry["result"]) == (None, None, None)


async def test_card_rows_are_ranked_and_cut_with_the_rest(db, http):
    cards = []
    for n in range(1, 10):
        found = await gate(db, f"Card number {n}")
        await done(http, found, changed=CHANGED)
        await aged(db, found, hours=n)
        cards.append(str(key(found)))
    between = await job(db, ago=timedelta(hours=2, minutes=30), pr=False)

    rows = await recent(http)

    assert [e["id"] for e in rows] == [*cards[:2], str(between), *cards[2:7]]
