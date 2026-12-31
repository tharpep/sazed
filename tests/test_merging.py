"""Merging from the console: the routes, the presses and following the merge live.

GitHub is faked at the gateway's HTTP surface and the stores as `waits_world` does.
The rules that need real SQL are in tests/db/test_merging_db.py.
"""

import asyncio
import importlib
import time
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from app.board import service
from app.config import settings
from app.jobs import ci_watch
from app.main import app
from tests.merge_world import MERGE_SHA, Card, Garden
from tests.waits_world import DAY, HOUR

KEY = "s3cret-key"
VIEW = set(
    "card_id repo number url title project part waiting_since state head_sha changes try_it why "
    "review checks additions deletions warnings can_merge blocked refused deploys merged_at live "
    "undo undoes next left".split()
)
SENTENCES = ["Only this change is removed.", "Anything merged since stays."]
LOG = "https://github.com/someone/garden/actions/runs/1"
MINUTE = timedelta(minutes=1)


def merging():
    return importlib.import_module("app.board.merging")


@pytest.fixture
def garden(monkeypatch) -> Garden:
    return Garden(monkeypatch)


@pytest_asyncio.fixture
async def api(garden, monkeypatch):
    monkeypatch.setattr(settings, "api_key", KEY)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", headers={"X-API-Key": KEY}
    ) as client:
        yield client


async def view(api, card) -> dict:
    card_id = card if isinstance(card, str) else card.id
    response = await api.get(f"/board/{card_id}/merge")
    assert response.status_code == 200, response.text
    return response.json()


async def press(api, card: Card, head: str | None = None) -> httpx.Response:
    return await api.post(f"/board/{card.id}/merge", json={"head_sha": head or card.head})


async def undo(api, card: Card) -> httpx.Response:
    return await api.post(f"/board/{card.id}/merge/undo")


def refusal(response: httpx.Response, status: int, code: str) -> dict:
    assert response.status_code == status, response.text
    detail = response.json()["detail"]
    assert detail["code"] == code, detail
    return detail


def nothing_merged(garden: Garden, card: Card) -> None:
    assert not garden.pull(card)["merged"]
    assert garden.events_of("merged_here") == []
    assert garden.item(card.uuid)["status"] == "shortlisted"


def recorded_once(garden: Garden, card: Card) -> dict:
    [event] = garden.events_of("merged_here")
    assert (event["item_id"], event["actor"]) == (card.uuid, "pryce")
    detail = event["detail"]
    assert (detail["repo"].lower(), detail["number"]) == (garden.repo, card.number)
    assert (detail["sha"], detail["head_sha"]) == (MERGE_SHA, card.head)
    return detail


@pytest.mark.parametrize(
    "method, end", [("GET", "/merge"), ("POST", "/merge"), ("POST", "/merge/undo")]
)
@pytest.mark.parametrize("key", ["", "wrong"])
async def test_the_routes_need_the_key(api, garden, method, end, key):
    card = garden.ready()
    response = await api.request(
        method, f"/board/{card.id}{end}", headers={"X-API-Key": key}, json={"head_sha": card.head}
    )
    assert response.status_code == 401, response.text
    assert garden.gateway.merges == []


@pytest.mark.parametrize("which", ["job", "unknown", "no_pull_request"])
async def test_a_card_with_no_pull_request_or_of_another_kind_is_not_found(api, garden, which):
    card_id = {
        "job": lambda: garden.loose_job("loose"),
        "unknown": lambda: f"item:{uuid.uuid4()}",
        "no_pull_request": lambda: garden.card("bare", summary="", why="", note=None),
    }[which]()
    body = {"head_sha": "a" * 40}
    for response in (
        await api.get(f"/board/{card_id}/merge"),
        await api.post(f"/board/{card_id}/merge", json=body),
    ):
        assert response.status_code == 404, response.text
        assert response.json()["detail"] != "Not Found"
    assert garden.gateway.merges == []


async def test_the_view_of_a_ready_card_says_what_would_be_merged(api, garden):
    step = garden.project("garden")
    card = garden.ready(step=step)
    found = await view(api, card)
    assert set(found) == VIEW
    assert (found["card_id"], found["number"], found["head_sha"]) == (
        card.id,
        card.number,
        card.head,
    )
    assert found["repo"].lower() == garden.repo
    assert found["url"] == f"https://github.com/{garden.repo}/pull/{card.number}"
    assert found["title"] == "Water the beds"
    assert found["project"] == {"slug": "garden", "name": "Garden"}
    assert found["state"] == "open"
    assert found["changes"] == ["Waters the beds at dawn.", "Skips a day after rain."]
    assert found["try_it"] == ["Open the garden page."]
    assert found["review"] == {"verdict": "approve", "by": "Claude Sonnet"}
    assert found["checks"] == {"state": "passing", "passed": 2, "total": 2, "failed": []}
    assert (found["additions"], found["deletions"]) == (40, 3)
    assert (found["warnings"], found["can_merge"], found["blocked"]) == ([], True, None)
    assert found["deploys"] == {"by_itself": True, "minutes": 3}
    for empty in ("refused", "merged_at", "live", "undo", "undoes", "next"):
        assert found[empty] is None, empty
    assert found["left"] == 0


async def test_the_title_is_the_short_name_when_there_is_one(api, garden):
    card = garden.ready()
    garden.item(card.uuid).update(short="Beds stay wet", short_for="Water the beds")
    assert (await view(api, card))["title"] == "Beds stay wet"


async def test_a_card_on_no_project_has_no_project(api, garden):
    assert (await view(api, garden.ready()))["project"] is None


async def test_the_view_is_read_fresh_from_github(api, garden):
    card = garden.ready()
    garden.pull(card).update(head_sha="f" * 40, body="## Summary\n- Something newer.")
    garden.gateway.ci("f" * 40, "pending", ("tests", None))
    found = await view(api, card)
    assert (found["head_sha"], found["changes"]) == ("f" * 40, ["Something newer."])
    assert (found["checks"]["state"], found["blocked"], found["can_merge"]) == (
        "running",
        "running",
        False,
    )


async def test_the_view_names_the_checks_that_failed(api, garden):
    card = garden.ready()
    garden.gateway.ci(card.head, "failure", ("lint", "success"), ("tests", "failure"))
    found = await view(api, card)
    assert found["checks"] == {"state": "failing", "passed": 1, "total": 2, "failed": ["tests"]}
    assert (found["blocked"], found["can_merge"], found["warnings"]) == (
        "failing",
        False,
        ["failing"],
    )


async def test_the_stricter_of_the_job_and_body_reviews_is_shown(api, garden):
    card = garden.ready()
    garden.reviews[card.number] = {
        "agent": "gemini",
        "result": "## Verdict\n**Request changes**",
        "meta": {},
    }
    found = await view(api, card)
    assert found["review"] == {"verdict": "request_changes", "by": "Gemini"}
    assert found["blocked"] == "changes_requested"


async def test_next_is_a_clean_card_of_the_same_project_then_the_longest_waiting(api, garden):
    mine = garden.project("garden")
    theirs = garden.project("orchard")
    card = garden.ready("here", mine)
    old = garden.ready("old", theirs, ago=9 * DAY)
    near = garden.ready("near", mine, ago=2 * HOUR)
    garden.ready("unreviewed", mine, ago=20 * DAY, verdict=None)
    found = await view(api, card)
    assert (found["next"]["card_id"], found["next"]["title"]) == (near.id, "Water the beds")
    assert found["left"] == 3
    garden.item(near.uuid).update(status="dismissed")
    found = await view(api, card)
    assert (found["next"]["card_id"], found["left"]) == (old.id, 2)


async def test_a_card_that_did_not_go_live_is_not_counted_as_left_to_merge(api, garden):
    card = garden.ready("here")
    failed = garden.ready("failed")
    garden.merged(failed)
    garden.happened(failed, "not_live", HOUR, url=LOG)
    found = await view(api, card)
    assert (found["next"], found["left"]) == (None, 0)


async def test_a_press_merges_exactly_the_sha_that_was_shown(api, garden):
    card = garden.ready()
    shown = await view(api, card)
    response = await press(api, card, shown["head_sha"])
    assert response.status_code == 200, response.text
    [(_, _, sent)] = garden.gateway.merges
    assert sent == {"sha": card.head}
    found = response.json()
    assert set(found) == VIEW
    assert (found["state"], found["can_merge"]) == ("merged", False)
    assert found["merged_at"]
    assert found["live"]["state"] == "waiting"
    assert recorded_once(garden, card)["base"] == "main"
    assert garden.item(card.uuid)["status"] == "done"
    assert garden.snaps[(garden.repo, card.number)]["state"] == "merged"


async def test_the_branch_merged_into_is_recorded_and_asked_about(api, garden):
    card = garden.ready(base="release")
    assert (await press(api, card)).status_code == 200
    assert recorded_once(garden, card)["base"] == "release"
    await merging().follow()
    asked = [q for _, q, _ in garden.gateway.asked_deploys if "sha" in q]
    assert asked
    assert all((q["sha"], q["branch"]) == (MERGE_SHA, "release") for q in asked)


async def test_a_moved_head_merges_nothing(api, garden):
    card = garden.ready()
    garden.pull(card)["head_sha"] = "f" * 40
    garden.gateway.ci("f" * 40, "success", ("tests", "success"))
    detail = refusal(await press(api, card), 409, "changed")
    assert detail["view"]["head_sha"] == "f" * 40
    assert garden.gateway.merges == []
    nothing_merged(garden, card)


async def test_a_head_that_moves_during_the_press_merges_nothing(api, garden):
    card = garden.ready()

    async def push():
        garden.pull(card)["head_sha"] = "f" * 40

    garden.gateway.before_merge = push
    response = await press(api, card)
    assert response.status_code == 409, response.text
    [(_, _, sent)] = garden.gateway.merges
    assert sent == {"sha": card.head}
    nothing_merged(garden, card)


def _failing(garden, card):
    garden.gateway.ci(card.head, "failure", ("tests", "failure"))


def _running(garden, card):
    garden.gateway.ci(card.head, "pending", ("tests", None))


def _draft(garden, card):
    garden.pull(card)["draft"] = True


def _conflict(garden, card):
    garden.pull(card)["mergeable"] = False


def _changes(garden, card):
    garden.pull(card)["body"] = "## Review\nVerdict: request changes\n"


def _closed(garden, card):
    garden.pull(card)["state"] = "closed"


def _young(garden, card):
    garden.gateway.ci(card.head, "none")
    garden.pull(card)["created_at"] = datetime.now(UTC).isoformat()


@pytest.mark.parametrize(
    "spoil, reason",
    [
        (_failing, "failing"),
        (_running, "running"),
        (_draft, "draft"),
        (_conflict, "conflict"),
        (_changes, "changes_requested"),
        (_closed, "closed"),
        (_young, "running"),
    ],
    ids=["failing", "running", "draft", "conflict", "changes", "closed", "young_no_checks"],
)
async def test_a_blocked_pull_request_is_not_merged(api, garden, spoil, reason):
    card = garden.ready()
    spoil(garden, card)
    detail = refusal(await press(api, card), 409, "blocked")
    assert detail["reason"] == reason
    assert detail["view"]["blocked"] == reason
    assert garden.gateway.merges == []
    nothing_merged(garden, card)


async def test_an_old_pull_request_with_no_checks_and_unknown_fit_merges(api, garden):
    card = garden.ready(mergeable=None)
    garden.gateway.ci(card.head, "none")
    response = await press(api, card)
    assert response.status_code == 200, response.text
    recorded_once(garden, card)


@pytest.mark.parametrize("body", [{}, {"head_sha": None}, {"sha": "a" * 40}])
async def test_a_press_that_names_no_head_merges_nothing(api, garden, body):
    card = garden.ready()
    response = await api.post(f"/board/{card.id}/merge", json=body)
    assert response.status_code == 422, response.text
    assert garden.gateway.merges == []


async def test_githubs_refusal_is_told_and_shown_until_the_head_moves(api, garden):
    card = garden.ready()
    garden.gateway.on_merge = "refuse:A required check has not run."
    detail = refusal(await press(api, card), 409, "refused")
    assert detail["reason"] == "A required check has not run."
    assert detail["view"]["refused"] == "A required check has not run."
    nothing_merged(garden, card)
    [event] = garden.events_of("merge_refused")
    assert (event["detail"]["number"], event["detail"]["head_sha"]) == (card.number, card.head)
    assert event["detail"]["reason"] == "A required check has not run."
    found = await view(api, card)
    assert found["refused"] == "A required check has not run."
    assert "refused" in found["warnings"]
    garden.pull(card)["head_sha"] = "f" * 40
    garden.gateway.ci("f" * 40, "success", ("tests", "success"))
    found = await view(api, card)
    assert (found["refused"], found["warnings"]) == (None, [])


LOST = [httpx.ReadTimeout, httpx.ConnectError, httpx.RemoteProtocolError, 500, 502, 503, 504]
LOST_IDS = ["timeout", "no_connection", "dropped", "500", "502", "503", "504"]


@pytest.mark.parametrize("outcome", LOST, ids=LOST_IDS)
async def test_a_lost_answer_for_a_merge_that_happened_is_a_success(api, garden, outcome):
    card = garden.ready()
    garden.gateway.on_merge, garden.gateway.merged_anyway = outcome, True
    response = await press(api, card)
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "merged"
    recorded_once(garden, card)
    assert garden.item(card.uuid)["status"] == "done"
    assert len(garden.gateway.merges) == 1


@pytest.mark.parametrize("outcome", LOST, ids=LOST_IDS)
async def test_a_lost_answer_for_a_merge_that_did_not_happen_is_not_merged(api, garden, outcome):
    card = garden.ready()
    garden.gateway.on_merge = outcome
    refusal(await press(api, card), 502, "not_merged")
    nothing_merged(garden, card)
    assert len(garden.gateway.merges) == 1


async def test_a_merge_that_cannot_be_looked_up_is_unknown(api, garden):
    card = garden.ready()
    garden.gateway.on_merge, garden.gateway.merged_anyway = "dark", True
    refusal(await press(api, card), 502, "unknown")
    assert garden.events_of("merged_here") == []
    assert garden.item(card.uuid)["status"] == "shortlisted"


async def test_another_head_merged_meanwhile_is_not_reported_as_this_press(api, garden):
    card = garden.ready()

    async def someone_else():
        garden.pull(card)["head_sha"] = "f" * 40
        garden.gateway.merge_it(garden.repo, card.number)

    garden.gateway.before_merge = someone_else
    garden.gateway.on_merge = httpx.ReadTimeout
    response = await press(api, card)
    assert response.status_code in (409, 502), response.text
    assert len(garden.gateway.merges) == 1
    assert garden.events_of("merged_here") == []


async def test_a_gateway_failure_before_the_merge_call_is_not_merged(api, garden):
    card = garden.ready()
    garden.gateway.down = True
    refusal(await press(api, card), 502, "not_merged")
    assert garden.gateway.merges == []
    nothing_merged(garden, card)


async def test_a_second_press_merges_nothing_more_and_records_nothing_more(api, garden):
    card = garden.ready()
    first = await press(api, card)
    second = await press(api, card)
    assert (first.status_code, second.status_code) == (200, 200), second.text
    assert second.json()["state"] == "merged"
    assert len(garden.gateway.merges) == 1
    recorded_once(garden, card)


async def test_two_presses_at_once_merge_once(api, garden):
    card = garden.ready()
    answers = await asyncio.gather(press(api, card), press(api, card))
    assert [a.status_code for a in answers] == [200, 200], [a.text for a in answers]
    assert len(garden.gateway.merges) == 1
    recorded_once(garden, card)


async def test_a_pull_request_already_merged_on_github_answers_with_its_view(api, garden):
    card = garden.ready()
    garden.gateway.merge_it(garden.repo, card.number)
    response = await press(api, card)
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "merged"
    assert garden.gateway.merges == []


async def test_the_webhook_may_close_the_card_before_the_press_returns(api, garden):
    from app.backlog import store as backlog

    card = garden.ready()

    async def webhook():
        garden.gateway.merge_it(garden.repo, card.number)
        await backlog.close_for_merged_pr(garden.repo, card.number)

    garden.gateway.before_merge = webhook
    garden.gateway.on_merge = httpx.ReadTimeout
    response = await press(api, card)
    assert response.status_code == 200, response.text
    recorded_once(garden, card)
    assert garden.item(card.uuid)["status"] == "done"


async def test_a_worker_job_behind_the_card_is_settled_as_merged(api, garden):
    card = garden.ready()
    job_id = garden.worker_job(card)
    response = await press(api, card)
    assert response.status_code == 200, response.text
    assert (job_id, {"ci_state": "merged"}) in garden.outcomes


async def merged_by_press(api, garden, card: Card) -> None:
    response = await press(api, card)
    assert response.status_code == 200, response.text


def undo_cards(garden: Garden) -> list[dict]:
    return [
        i for i in garden.items if i["title"].startswith("Take back") and i["status"] != "dismissed"
    ]


async def test_undo_of_a_card_that_is_not_merged_makes_nothing(api, garden):
    card = garden.ready()
    response = await undo(api, card)
    assert response.status_code == 409, response.text
    assert garden.gateway.reverts == []
    assert undo_cards(garden) == []
    assert garden.events_of("undo_opened") == []


async def test_undo_opens_a_revert_and_files_its_card(api, garden):
    step = garden.project("garden")
    card = garden.ready(step=step)
    garden.item(card.uuid).update(part="beds", repos=[garden.repo])
    await merged_by_press(api, garden, card)
    response = await undo(api, card)
    assert response.status_code == 201, response.text
    found = response.json()
    assert set(found) == VIEW
    [made] = undo_cards(garden)
    assert found["card_id"] == f"item:{made['id']}"
    assert made["title"] == "Take back: Water the beds"
    assert (made["workstream_id"], made["part"]) == (uuid.UUID(step), "beds")
    assert made["repos"] == [garden.repo]
    assert made["summary"] == " ".join(SENTENCES)
    assert made["pr_repo"].lower() == garden.repo
    assert (made["pr_number"], found["number"]) == (card.number + 1, card.number + 1)
    assert made["status"] in ("new", "shortlisted")

    [(path, _, sent)] = garden.gateway.reverts
    assert path.endswith(f"/pulls/{card.number}/revert")
    assert sent["title"] == "revert: Water the beds"
    assert "## Summary" in sent["body"]
    for line in (*[f"- {s}" for s in SENTENCES], f"Reverts #{card.number}", "Kind: fix"):
        assert line in sent["body"].splitlines(), line
    assert f"Card: {str(made['id'])[:8]}" in sent["body"].splitlines()

    assert found["changes"] == SENTENCES
    assert found["undoes"] == {"number": card.number, "was_live": False}
    assert found["warnings"] == ["undo"]
    assert (await view(api, card))["undo"] == f"item:{made['id']}"

    [opened] = garden.events_of("undo_opened", card.uuid)
    assert opened["detail"]["undo_number"] == card.number + 1
    assert str(made["id"]) in str(opened["detail"]["undo_card"])
    assert (opened["actor"], opened["detail"]["number"]) == ("pryce", card.number)
    [undoes] = garden.events_of("undoes", made["id"])
    assert undoes["detail"]["undone_number"] == card.number
    assert str(card.uuid) in str(undoes["detail"]["undone_card"])
    assert undoes["detail"]["was_live"] is False


async def test_the_undo_remembers_that_the_change_was_live(api, garden):
    card = garden.ready()
    await merged_by_press(api, garden, card)
    garden.gateway.deploy |= {"state": "live", "at": datetime.now(UTC).isoformat()}
    await merging().follow()
    response = await undo(api, card)
    assert response.status_code == 201, response.text
    assert response.json()["undoes"] == {"number": card.number, "was_live": True}


async def test_a_long_title_is_cut_to_72_in_the_reverts_title(api, garden):
    card = garden.ready(title="Water " + "every bed " * 12)
    await merged_by_press(api, garden, card)
    assert (await undo(api, card)).status_code == 201
    [(_, _, sent)] = garden.gateway.reverts
    assert sent["title"].startswith("revert: Water every bed")
    assert 60 < len(sent["title"]) <= 72


async def test_asking_for_the_undo_again_gives_the_same_card(api, garden):
    card = garden.ready()
    await merged_by_press(api, garden, card)
    first = await undo(api, card)
    second = await undo(api, card)
    assert (first.status_code, second.status_code) == (201, 200), second.text
    assert first.json()["card_id"] == second.json()["card_id"]
    assert len(garden.gateway.reverts) == 1
    assert len(undo_cards(garden)) == 1
    assert len(garden.events_of("undo_opened")) == 1


@pytest.mark.parametrize(
    "outcome",
    ["refuse:This pull request cannot be reverted.", 502, httpx.ReadTimeout, httpx.ConnectError],
    ids=["refused", "502", "timeout", "no_connection"],
)
async def test_a_failed_revert_leaves_no_card_without_a_pull_request(api, garden, outcome):
    card = garden.ready()
    await merged_by_press(api, garden, card)
    garden.gateway.on_revert = outcome
    response = await undo(api, card)
    assert response.status_code in (409, 502), response.text
    assert [i for i in undo_cards(garden) if not i["pr_number"]] == []
    assert garden.events_of("undo_opened") == []
    assert (await view(api, card))["undo"] is None
    garden.gateway.on_revert = "ok"
    response = await undo(api, card)
    assert response.status_code == 201, response.text
    [made] = undo_cards(garden)
    assert made["pr_number"]


async def test_a_merged_undo_marks_nothing_on_the_first_card(api, garden):
    card = garden.ready()
    await merged_by_press(api, garden, card)
    made = (await undo(api, card)).json()
    before = [e["kind"] for e in garden.events if e["item_id"] == card.uuid]
    response = await api.post(
        f"/board/{made['card_id']}/merge", json={"head_sha": made["head_sha"]}
    )
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "merged"
    assert [e["kind"] for e in garden.events if e["item_id"] == card.uuid] == before
    first = await view(api, card)
    assert (first["state"], first["undo"]) == ("merged", made["card_id"])


def deployed(garden: Garden, state: str, url: str | None = None) -> str | None:
    at = datetime.now(UTC).replace(microsecond=0).isoformat() if state == "live" else None
    garden.gateway.deploy |= {"state": state, "at": at, "url": url}
    return at


def words(garden: Garden, card: Card) -> list[str]:
    final = ("went_live", "not_live", "no_deploy")
    return [e["kind"] for e in garden.events if e["item_id"] == card.uuid and e["kind"] in final]


def same_moment(one: str, other: str) -> bool:
    return datetime.fromisoformat(one) == datetime.fromisoformat(other)


def asked_about_the_merge(garden: Garden) -> int:
    return sum("sha" in q for _, q, _ in garden.gateway.asked_deploys)


async def test_a_merge_that_goes_live_is_recorded_once(api, garden):
    card = garden.ready()
    await merged_by_press(api, garden, card)
    at = deployed(garden, "live")
    await merging().follow()
    asked = asked_about_the_merge(garden)
    await merging().follow()
    assert words(garden, card) == ["went_live"]
    [event] = garden.events_of("went_live")
    assert event["actor"] == "sazed:github"
    assert event["detail"]["number"] == card.number
    assert same_moment(event["detail"]["at"], at)
    assert asked_about_the_merge(garden) == asked
    found = (await view(api, card))["live"]
    assert found["state"] == "live"
    assert same_moment(found["at"], at)


async def test_a_running_deploy_is_still_waiting(api, garden):
    card = garden.ready()
    await merged_by_press(api, garden, card)
    deployed(garden, "running")
    garden.age(card, minutes=30)
    await merging().follow()
    assert words(garden, card) == []
    assert (await view(api, card))["live"]["state"] == "waiting"


async def test_a_failed_deploy_later_overtaken_becomes_live(api, garden):
    card = garden.ready()
    await merged_by_press(api, garden, card)
    deployed(garden, "failed", LOG)
    await merging().follow()
    await merging().follow()
    assert words(garden, card) == ["not_live"]
    [event] = garden.events_of("not_live")
    assert (event["actor"], event["detail"]["url"]) == ("sazed:github", LOG)
    found = await view(api, card)
    assert (found["live"]["state"], found["live"]["url"]) == ("failed", LOG)
    assert "not_live" in found["warnings"]
    at = deployed(garden, "live")
    await merging().follow()
    await merging().follow()
    assert words(garden, card) == ["not_live", "went_live"]
    found = await view(api, card)
    assert found["live"]["state"] == "live"
    assert same_moment(found["live"]["at"], at)
    assert "not_live" not in found["warnings"]


async def test_a_repo_that_does_not_go_live_by_itself_says_none(api, garden):
    card = garden.ready()
    await merged_by_press(api, garden, card)
    garden.gateway.deploy |= {"by_itself": False, "minutes": None}
    await merging().follow()
    await merging().follow()
    assert words(garden, card) == ["no_deploy"]
    found = await view(api, card)
    assert found["live"]["state"] == "none"
    assert found["deploys"] == {"by_itself": False, "minutes": None}


async def test_no_deploy_is_waited_for_ten_minutes(api, garden):
    card = garden.ready()
    await merged_by_press(api, garden, card)
    garden.age(card, minutes=8)
    await merging().follow()
    assert words(garden, card) == []
    assert (await view(api, card))["live"]["state"] == "waiting"
    garden.age(card, minutes=12)
    await merging().follow()
    await merging().follow()
    assert words(garden, card) == ["no_deploy"]
    assert (await view(api, card))["live"]["state"] == "none"


async def test_a_merge_older_than_three_days_is_not_asked_about(garden):
    card = garden.ready()
    garden.merged(card, 4 * DAY)
    deployed(garden, "live")
    await merging().follow()
    assert words(garden, card) == []
    assert asked_about_the_merge(garden) == 0


@pytest.mark.parametrize("failure", ["down", "error"])
async def test_a_gateway_that_cannot_say_records_nothing(api, garden, failure):
    card = garden.ready()
    await merged_by_press(api, garden, card)
    if failure == "down":
        garden.gateway.down = True
    else:
        garden.gateway.deploy = None
    await merging().follow()
    assert words(garden, card) == []
    if failure == "error":
        assert (await view(api, card))["live"]["state"] == "waiting"


async def test_opening_the_view_takes_the_same_step(api, garden):
    card = garden.ready()
    await merged_by_press(api, garden, card)
    deployed(garden, "live")
    assert (await view(api, card))["live"]["state"] == "live"
    assert words(garden, card) == ["went_live"]


@pytest.fixture
def quiet_tick(monkeypatch):
    """A ci_watch tick with no job to check, nothing to resume and no snapshot to take."""
    monkeypatch.setattr(ci_watch.store, "awaiting_ci", AsyncMock(return_value=[]))
    monkeypatch.setattr(ci_watch.service, "resume_rate_limited", AsyncMock(return_value=0))
    monkeypatch.setattr(ci_watch, "snapshot_prs", AsyncMock())


async def test_each_ci_watch_tick_follows_the_merges(garden, quiet_tick):
    card = garden.ready()
    garden.merged(card)
    deployed(garden, "live")
    await ci_watch._tick(1, None)
    assert words(garden, card) == ["went_live"]


async def test_a_hanging_gateway_cannot_hold_the_tick(garden, quiet_tick, monkeypatch):
    card = garden.ready()
    garden.merged(card)
    garden.gateway.hang_deploys = True
    for module in (ci_watch, merging()):
        for name in dir(module):
            if name.endswith("BUDGET_S"):
                monkeypatch.setattr(module, name, 0.2)
    started = time.monotonic()
    await asyncio.wait_for(ci_watch._tick(1, None), 5)
    assert time.monotonic() - started < 2
    assert asked_about_the_merge(garden) >= 1
    assert words(garden, card) == []


async def board_card(card: Card) -> dict:
    [found] = [c for c in await service.cards(all_done=True) if c["id"] == card.id]
    return found


async def waits_on(garden: Garden) -> dict[str, dict]:
    return {w["card_id"]: w for w in await garden.listed("garden")}


def did_not_go_live(garden: Garden, ago: timedelta = DAY) -> Card:
    card = garden.ready(step=garden.project("garden"))
    garden.merged(card, ago)
    garden.happened(card, "not_live", ago - MINUTE, url=LOG)
    return card


async def test_a_merged_card_that_did_not_go_live_still_waits(garden):
    card = did_not_go_live(garden)
    found = await board_card(card)
    assert (found["stage"], found["not_live"], found["merges"]) == ("done", True, True)
    wait = (await waits_on(garden))[card.id]
    assert (wait["kind"], wait["look"], wait["by_hand"]) == ("merge", ["not_live"], False)


async def test_it_stops_waiting_after_seven_days(garden):
    card = did_not_go_live(garden, 8 * DAY)
    newer = garden.ready("newer", str(garden.steps[0]["id"]))
    garden.merged(newer, 6 * DAY)
    garden.happened(newer, "not_live", 6 * DAY - MINUTE, url=LOG)
    found = await waits_on(garden)
    assert newer.id in found
    assert card.id not in found


async def test_it_stops_waiting_once_it_goes_live(garden):
    card = did_not_go_live(garden)
    garden.happened(card, "went_live", HOUR, at=datetime.now(UTC).isoformat())
    assert (await board_card(card))["not_live"] is False
    assert card.id not in await waits_on(garden)


async def test_it_waits_while_its_undo_is_open_and_stops_when_that_merges(api, garden):
    card = did_not_go_live(garden)
    response = await undo(api, card)
    assert response.status_code == 201, response.text
    made = response.json()
    assert made["undoes"] == {"number": card.number, "was_live": False}
    assert (await waits_on(garden))[card.id]["look"] == ["not_live"]
    response = await api.post(
        f"/board/{made['card_id']}/merge", json={"head_sha": made["head_sha"]}
    )
    assert response.status_code == 200, response.text
    assert card.id not in await waits_on(garden)
    assert (await board_card(card))["not_live"] is False


@pytest.mark.parametrize(
    "ago, here, merges",
    [(HOUR, True, True), (6 * DAY, True, True), (8 * DAY, True, False), (HOUR, False, False)],
    ids=["just_merged_here", "six_days", "eight_days", "merged_elsewhere"],
)
async def test_a_merged_card_opens_the_merge_view_for_a_week_if_merged_here(
    garden, ago, here, merges
):
    card = garden.ready()
    garden.merged(card, ago, here=here)
    assert (await board_card(card))["merges"] is merges


async def test_a_card_opens_the_merge_view_when_it_waits_to_be_merged(garden):
    ready = garden.ready("ready")
    failing = garden.ready("failing")
    garden.snaps[(garden.repo, failing.number)]["checks"] = {"state": "failing", "runs": []}
    bare = garden.card("bare", summary="", why="", note=None)
    job = garden.loose_job("loose")
    found = {c["id"]: c for c in await service.cards(all_done=True)}
    assert found[ready.id]["merges"] is True
    for other in (failing.id, bare, job):
        assert found[other]["merges"] is False
    assert all(c["not_live"] is False for c in found.values())
