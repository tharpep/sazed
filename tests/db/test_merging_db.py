"""Merging on real rows: what is recorded once, what follow() picks up, and what the board reads.

Only the gateway is faked.
"""

import asyncio
import importlib
import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio

from app.board import names, projects, service
from app.config import settings
from app.main import app
from tests.merge_gateway import MERGE_SHA, Gateway

REPO = "someone/garden"
LOG = "https://github.com/someone/garden/actions/runs/1"
FINAL = ("went_live", "not_live", "no_deploy")
PRESSED = ("merge_sent", "merge_unsent", "merged_here")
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


def merging():
    return importlib.import_module("app.board.merging")


@pytest_asyncio.fixture
async def db(pool, monkeypatch):
    for statement in _CLEAR:
        await pool.execute(statement)
    monkeypatch.setattr(names, "name_soon", lambda: None)
    return pool


@pytest.fixture
def gateway(monkeypatch) -> Gateway:
    return Gateway(monkeypatch)


@pytest_asyncio.fixture
async def api(monkeypatch):
    monkeypatch.setattr(settings, "api_key", "")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def _step() -> uuid.UUID:
    await projects.create_project(slug="garden", title="Garden")
    return uuid.UUID((await projects.create_workstream("garden", title="A walk"))["id"])


async def _card(db, gateway, *, number: int = 12, step: uuid.UUID | None = None) -> uuid.UUID:
    gateway.open(REPO, number, head=f"{number:040x}", title=f"Water bed {number}")
    return await db.fetchval(
        """
        INSERT INTO backlog_items
            (type, status, title, fingerprint, source, pr_repo, pr_number, workstream_id)
        VALUES ('planned', 'shortlisted', $1, $1, 'console', $2, $3, $4)
        RETURNING id
        """,
        f"Water bed {number}",
        REPO,
        number,
        step,
    )


async def _merged(db, gateway, *, number: int, ago: timedelta, sha: str = MERGE_SHA) -> uuid.UUID:
    """A card merged from the console `ago`, as the press leaves it."""
    card = await _card(db, gateway, number=number)
    gateway.merge_it(REPO, number)
    at = datetime.now(UTC) - ago
    gateway.pulls[(REPO, number)] |= {"merged_at": at.isoformat(), "merge_commit_sha": sha}
    await db.execute(
        "UPDATE backlog_items SET status = 'done', decided_at = $2 WHERE id = $1", card, at
    )
    await _event(db, card, "merged_here", ago, number=number, sha=sha, base="main")
    return card


async def _event(db, card: uuid.UUID, kind: str, ago: timedelta, **detail) -> None:
    await db.execute(
        """
        INSERT INTO card_events (item_id, at, kind, actor, detail)
        VALUES ($1, $2, $3, $4, $5::jsonb)
        """,
        card,
        datetime.now(UTC) - ago,
        kind,
        "pryce" if kind in PRESSED else "sazed:github",
        json.dumps({"repo": REPO} | detail),
    )


async def _kinds(db, card: uuid.UUID, *wanted: str) -> list[str]:
    rows = await db.fetch(
        "SELECT kind FROM card_events WHERE item_id = $1 AND kind = ANY($2::text[]) ORDER BY id",
        card,
        list(wanted),
    )
    return [r["kind"] for r in rows]


async def _press(api, gateway, card: uuid.UUID, number: int = 12) -> httpx.Response:
    head = gateway.pulls[(REPO, number)]["head_sha"]
    return await api.post(f"/board/item:{card}/merge", json={"head_sha": head})


async def _take_backs(db) -> list[dict]:
    rows = await db.fetch(
        """
        SELECT id, pr_number FROM backlog_items
        WHERE title LIKE 'Take back:%' AND status <> 'dismissed'
        """
    )
    return [dict(r) for r in rows]


async def test_two_presses_at_once_record_one_merge(db, gateway, api):
    card = await _card(db, gateway)
    answers = await asyncio.gather(*(_press(api, gateway, card) for _ in range(2)))
    assert [a.status_code for a in answers] == [200, 200], [a.text for a in answers]
    assert len(gateway.merges) == 1
    assert await _kinds(db, card, "merged_here") == ["merged_here"]
    assert await db.fetchval("SELECT status FROM backlog_items WHERE id = $1", card) == "done"
    third = await _press(api, gateway, card)
    assert third.status_code == 200, third.text
    assert await _kinds(db, card, "merged_here") == ["merged_here"]


async def test_each_word_is_recorded_once(db, gateway, api):
    card = await _merged(db, gateway, number=12, ago=timedelta(hours=1))
    gateway.deploy |= {"state": "failed", "url": LOG}
    await asyncio.gather(*(merging().follow() for _ in range(3)))
    await merging().follow()
    assert await _kinds(db, card, *FINAL) == ["not_live"]
    gateway.deploy |= {"state": "live", "at": datetime.now(UTC).isoformat(), "url": None}
    answers = await asyncio.gather(
        merging().follow(), api.get(f"/board/item:{card}/merge"), merging().follow()
    )
    assert answers[1].status_code == 200, answers[1].text
    await merging().follow()
    assert await _kinds(db, card, *FINAL) == ["not_live", "went_live"]


async def test_follow_asks_only_about_recent_merges_with_no_final_word(db, gateway):
    gateway.deploy |= {"state": "running"}
    day, hour = timedelta(days=1), timedelta(hours=1)
    merges = {
        "silent": (12, 2 * day),
        "old": (13, 8 * day),
        "live": (14, hour),
        "nothing": (15, hour),
        "failed": (16, hour),
    }
    cards = {
        name: await _merged(db, gateway, number=number, ago=ago, sha=f"{number:040d}")
        for name, (number, ago) in merges.items()
    }
    await _event(db, cards["live"], "went_live", hour, number=14, at=datetime.now(UTC).isoformat())
    await _event(db, cards["nothing"], "no_deploy", hour, number=15)
    await _event(db, cards["failed"], "not_live", hour, number=16, url=LOG)
    await merging().follow()
    asked = {q["sha"] for _, q, _ in gateway.asked_deploys if "sha" in q}
    assert asked == {f"{12:040d}", f"{15:040d}", f"{16:040d}"}


async def test_a_merge_that_lands_late_is_recorded_once_on_real_rows(db, gateway, api):
    card = await _card(db, gateway)
    gateway.on_merge = "late"
    response = await _press(api, gateway, card)
    assert (response.status_code, response.json()["detail"]["code"]) == (502, "unknown")
    assert (await _press(api, gateway, card)).status_code == 409
    assert await _kinds(db, card, *PRESSED) == ["merge_sent"]
    gateway.on_merge = "ok"
    gateway.land()
    at = datetime.now(UTC).replace(microsecond=0)
    gateway.pulls[(REPO, 12)]["merged_at"] = at.isoformat()
    path = f"/board/item:{card}/merge"
    await asyncio.gather(
        merging().follow(), api.get(path), api.get(f"{path}/live"), merging().follow()
    )
    await merging().follow()
    assert await _kinds(db, card, *PRESSED) == ["merge_sent", "merged_here"]
    recorded = await db.fetchval(
        "SELECT at FROM card_events WHERE item_id = $1 AND kind = 'merged_here'", card
    )
    assert recorded == at


async def test_a_sure_refusal_leaves_the_card_to_be_pressed_at_once(db, gateway, api):
    card = await _card(db, gateway)
    gateway.on_merge = 422
    response = await _press(api, gateway, card)
    assert (response.status_code, response.json()["detail"]["code"]) == (502, "not_merged")
    assert await _kinds(db, card, *PRESSED) == ["merge_sent", "merge_unsent"]
    gateway.on_merge = "ok"
    assert (await _press(api, gateway, card)).status_code == 200
    assert await _kinds(db, card, *PRESSED) == [
        "merge_sent",
        "merge_unsent",
        "merge_sent",
        "merged_here",
    ]


async def test_a_lost_revert_answer_ends_with_one_revert_and_one_card(db, gateway, api):
    card = await _card(db, gateway)
    assert (await _press(api, gateway, card)).status_code == 200
    path = f"/board/item:{card}/merge/undo"
    gateway.on_revert = "lost"
    assert (await api.post(path)).status_code in (201, 502)
    gateway.on_revert = "ok"
    response = await api.post(path)
    assert response.status_code in (200, 201), response.text
    [made] = await _take_backs(db)
    assert gateway.opened == [made["pr_number"]]
    assert response.json()["card_id"] == f"item:{made['id']}"
    assert await _kinds(db, card, "undo_opened") == ["undo_opened"]
    assert await _kinds(db, made["id"], "undoes") == ["undoes"]


@pytest.mark.parametrize("status", ["dismissed", "parked", "stale"])
async def test_a_put_away_undo_card_comes_back_on_real_rows(db, gateway, api, status):
    card = await _card(db, gateway)
    assert (await _press(api, gateway, card)).status_code == 200
    path = f"/board/item:{card}/merge/undo"
    made = (await api.post(path)).json()["card_id"]
    row = uuid.UUID(made.removeprefix("item:"))
    await db.execute("UPDATE backlog_items SET status = $2 WHERE id = $1", row, status)
    response = await api.post(path)
    assert response.status_code == 200, response.text
    assert response.json()["card_id"] == made
    assert await db.fetchval("SELECT status FROM backlog_items WHERE id = $1", row) == "new"
    assert len(gateway.reverts) == 1


async def test_day_five_turns_not_live_into_went_live(db, gateway):
    card = await _merged(db, gateway, number=12, ago=timedelta(days=5))
    await _event(db, card, "not_live", timedelta(days=5), number=12, url=LOG)
    gateway.deploy |= {"state": "live", "at": datetime.now(UTC).isoformat()}
    await merging().follow()
    assert await _kinds(db, card, *FINAL) == ["not_live", "went_live"]


async def test_a_taken_back_merge_is_not_followed_once_its_undo_merged(db, gateway, api):
    card = await _merged(db, gateway, number=12, ago=timedelta(days=1))
    await _event(db, card, "not_live", timedelta(hours=20), number=12, url=LOG)
    response = await api.post(f"/board/item:{card}/merge/undo")
    assert response.status_code == 201, response.text
    made = response.json()
    pressed = await api.post(f"/board/{made['card_id']}/merge", json={"head_sha": made["head_sha"]})
    assert pressed.status_code == 200, pressed.text
    gateway.deploy |= {"state": "live", "at": datetime.now(UTC).isoformat()}
    await merging().follow()
    assert (await api.get(f"/board/item:{card}/merge")).status_code == 200
    await merging().follow()
    assert await _kinds(db, card, *FINAL) == ["not_live"]


async def test_the_undo_card_is_made_once(db, gateway, api):
    card = await _card(db, gateway, step=await _step())
    assert (await _press(api, gateway, card)).status_code == 200
    path = f"/board/item:{card}/merge/undo"
    answers = await asyncio.gather(api.post(path), api.post(path))
    assert sorted(a.status_code for a in answers) == [200, 201], [a.text for a in answers]
    assert answers[0].json()["card_id"] == answers[1].json()["card_id"]
    third = await api.post(path)
    assert third.status_code == 200, third.text
    assert len(gateway.reverts) == 1
    [made] = await _take_backs(db)
    assert made["pr_number"] == 13
    assert await _kinds(db, card, "undo_opened") == ["undo_opened"]
    assert await _kinds(db, made["id"], "undoes") == ["undoes"]


@pytest.mark.parametrize("outcome", [502, httpx.ReadTimeout], ids=["502", "timeout"])
async def test_a_failed_revert_leaves_no_card_without_a_pull_request(db, gateway, api, outcome):
    card = await _card(db, gateway)
    assert (await _press(api, gateway, card)).status_code == 200
    gateway.on_revert = outcome
    response = await api.post(f"/board/item:{card}/merge/undo")
    assert response.status_code in (409, 502), response.text
    assert [c for c in await _take_backs(db) if c["pr_number"] is None] == []
    assert await _kinds(db, card, "undo_opened") == []
    gateway.on_revert = "ok"
    response = await api.post(f"/board/item:{card}/merge/undo")
    assert response.status_code == 201, response.text
    [made] = await _take_backs(db)
    assert made["pr_number"] == 13


async def _waits() -> dict[str, dict]:
    [garden] = await projects.list_projects()
    return {w["card_id"]: w for w in garden["waits"]}


async def _on_board(card: uuid.UUID) -> dict:
    cards = await service.cards(all_done=True)
    return next(c for c in cards if c["id"] == f"item:{card}")


async def test_a_change_that_did_not_go_live_waits_until_its_undo_merges(db, gateway, api):
    card = await _card(db, gateway, step=await _step())
    assert (await _press(api, gateway, card)).status_code == 200
    gateway.deploy |= {"state": "failed", "url": LOG}
    await merging().follow()
    found = await _on_board(card)
    assert (found["stage"], found["not_live"], found["merges"]) == ("done", True, True)
    wait = (await _waits())[f"item:{card}"]
    assert (wait["kind"], wait["look"]) == ("merge", ["not_live"])
    made = (await api.post(f"/board/item:{card}/merge/undo")).json()
    assert f"item:{card}" in await _waits()
    response = await api.post(
        f"/board/{made['card_id']}/merge", json={"head_sha": made["head_sha"]}
    )
    assert response.status_code == 200, response.text
    assert f"item:{card}" not in await _waits()
    assert (await _on_board(card))["not_live"] is False


async def test_a_later_live_word_ends_the_wait(db, gateway):
    step = await _step()
    card = await _merged(db, gateway, number=12, ago=timedelta(days=1))
    await db.execute("UPDATE backlog_items SET workstream_id = $2 WHERE id = $1", card, step)
    await _event(db, card, "not_live", timedelta(hours=20), number=12, url=LOG)
    assert f"item:{card}" in await _waits()
    await _event(db, card, "went_live", timedelta(hours=1), number=12)
    assert f"item:{card}" not in await _waits()
    assert (await _on_board(card))["not_live"] is False


async def test_merges_holds_for_a_week_after_a_merge_from_the_console(db, gateway):
    recent = await _merged(db, gateway, number=12, ago=timedelta(days=6))
    old = await _merged(db, gateway, number=13, ago=timedelta(days=8))
    assert (await _on_board(recent))["merges"] is True
    assert (await _on_board(old))["merges"] is False
