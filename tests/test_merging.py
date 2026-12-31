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

from app.board import projects, service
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
    "method, end",
    [("GET", "/merge"), ("POST", "/merge"), ("POST", "/merge/undo"), ("GET", "/merge/live")],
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
        await api.get(f"/board/{card_id}/merge/live"),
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
    assert found["blocked"] is None
    garden.pull(card)["head_sha"] = "f" * 40
    garden.gateway.ci("f" * 40, "success", ("tests", "success"))
    found = await view(api, card)
    assert (found["refused"], found["warnings"]) == (None, [])


UNSURE = [httpx.ReadTimeout, httpx.RemoteProtocolError, 500, 502, 503, 504, "garbage"]
UNSURE_IDS = ["timeout", "dropped", "500", "502", "503", "504", "broken_answer"]
SURE = [400, 403, 404, 422, httpx.ConnectError]
SURE_IDS = ["400", "403", "404", "422", "no_connection"]


def marks(garden: Garden, card: Card) -> list[str]:
    kinds = ("merge_sent", "merge_unsent", "merge_refused", "merged_here")
    return [e["kind"] for e in garden.events if e["item_id"] == card.uuid and e["kind"] in kinds]


async def lost(api, garden, card: Card | None = None) -> Card:
    """A card whose press timed out, with GitHub still calling its pull request open."""
    card = card or garden.ready()
    garden.gateway.on_merge = "late"
    refusal(await press(api, card), 502, "unknown")
    garden.gateway.on_merge = "ok"
    return card


@pytest.mark.parametrize("outcome", UNSURE, ids=UNSURE_IDS)
async def test_a_lost_answer_for_a_merge_that_happened_is_a_success(api, garden, outcome):
    card = garden.ready()
    garden.gateway.on_merge, garden.gateway.merged_anyway = outcome, True
    response = await press(api, card)
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "merged"
    recorded_once(garden, card)
    assert garden.item(card.uuid)["status"] == "done"
    assert len(garden.gateway.merges) == 1


@pytest.mark.parametrize("outcome", UNSURE, ids=UNSURE_IDS)
async def test_still_open_after_a_lost_answer_is_unknown(api, garden, outcome):
    card = garden.ready()
    garden.gateway.on_merge = outcome
    refusal(await press(api, card), 502, "unknown")
    nothing_merged(garden, card)
    assert len(garden.gateway.merges) == 1
    assert marks(garden, card) == ["merge_sent"]
    found = await view(api, card)
    assert (found["state"], found["blocked"], found["can_merge"]) == ("open", "sending", False)


@pytest.mark.parametrize("outcome", SURE, ids=SURE_IDS)
async def test_a_merge_that_surely_was_not_made_can_be_pressed_at_once(api, garden, outcome):
    card = garden.ready()
    garden.gateway.on_merge = outcome
    refusal(await press(api, card), 502, "not_merged")
    nothing_merged(garden, card)
    assert marks(garden, card) == ["merge_sent", "merge_unsent"]
    found = await view(api, card)
    assert (found["blocked"], found["can_merge"]) == (None, True)
    garden.gateway.on_merge = "ok"
    response = await press(api, card)
    assert response.status_code == 200, response.text
    assert len(garden.gateway.merges) == 2
    recorded_once(garden, card)


async def test_the_mark_is_written_before_the_merge_is_sent(api, garden):
    card = garden.ready(base="release")
    seen = []

    async def look():
        seen.extend(e["detail"] for e in garden.events_of("merge_sent", card.uuid))

    garden.gateway.before_merge = look
    assert (await press(api, card)).status_code == 200
    [mark] = seen
    assert (mark["repo"].lower(), mark["number"]) == (garden.repo, card.number)
    assert (mark["head_sha"], mark["base"]) == (card.head, "release")


async def test_a_409_that_cannot_be_checked_is_unknown(api, garden):
    card = garden.ready()
    garden.gateway.on_merge = "refuse_dark"
    refusal(await press(api, card), 502, "unknown")
    assert marks(garden, card) == ["merge_sent"]
    garden.gateway.down = False
    assert (await view(api, card))["blocked"] == "sending"


async def test_a_409_for_a_pull_request_found_merged_is_a_success(api, garden):
    card = garden.ready()

    async def someone_else():
        garden.gateway.merge_it(garden.repo, card.number)

    garden.gateway.before_merge = someone_else
    response = await press(api, card)
    assert response.status_code == 200, response.text
    recorded_once(garden, card)


async def test_a_merge_that_cannot_be_looked_up_is_unknown(api, garden):
    card = garden.ready()
    garden.gateway.on_merge, garden.gateway.merged_anyway = "dark", True
    refusal(await press(api, card), 502, "unknown")
    assert garden.events_of("merged_here") == []
    assert garden.item(card.uuid)["status"] == "shortlisted"
    garden.gateway.down = False
    assert (await view(api, card))["state"] == "merged"
    [event] = garden.events_of("merged_here")
    assert (event["item_id"], event["detail"]["head_sha"]) == (card.uuid, card.head)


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
    await view(api, card)
    await merging().follow()
    assert garden.events_of("merged_here") == []


async def test_a_gateway_failure_before_the_merge_call_is_not_merged(api, garden):
    card = garden.ready()
    garden.gateway.down = True
    refusal(await press(api, card), 502, "not_merged")
    assert garden.gateway.merges == []
    assert marks(garden, card) == []
    nothing_merged(garden, card)


async def test_a_gateway_failure_after_a_lost_answer_is_still_unknown(api, garden):
    card = await lost(api, garden)
    garden.gateway.down = True
    refusal(await press(api, card), 502, "unknown")
    garden.backdate(card, seconds=95)
    refusal(await press(api, card), 502, "unknown")
    assert len(garden.gateway.merges) == 1


async def test_a_press_while_sending_merges_nothing(api, garden):
    card = await lost(api, garden)
    detail = refusal(await press(api, card), 409, "blocked")
    assert (detail["reason"], detail["view"]["blocked"]) == ("sending", "sending")
    assert len(garden.gateway.merges) == 1
    nothing_merged(garden, card)


async def test_sending_lasts_90_seconds_and_then_it_can_be_pressed_again(api, garden):
    card = await lost(api, garden)
    garden.backdate(card, seconds=80)
    assert (await view(api, card))["blocked"] == "sending"
    garden.backdate(card, seconds=15)
    found = await view(api, card)
    assert (found["blocked"], found["can_merge"]) == (None, True)
    response = await press(api, card)
    assert response.status_code == 200, response.text
    assert len(garden.gateway.merges) == 2
    recorded_once(garden, card)


async def test_a_new_commit_is_not_sending(api, garden):
    card = await lost(api, garden)
    garden.pull(card)["head_sha"] = "f" * 40
    garden.gateway.ci("f" * 40, "success", ("tests", "success"))
    found = await view(api, card)
    assert (found["blocked"], found["can_merge"]) == (None, True)


async def test_two_presses_at_once_with_a_lost_answer_send_once(api, garden):
    card = garden.ready()
    garden.gateway.on_merge = "late"
    answers = await asyncio.gather(press(api, card), press(api, card))
    assert sorted(a.status_code for a in answers) == [409, 502], [a.text for a in answers]
    assert sorted(a.json()["detail"]["code"] for a in answers) == ["blocked", "unknown"]
    assert len(garden.gateway.merges) == 1


async def landed_late(api, garden) -> tuple[Card, datetime]:
    """A press that was not answered, whose merge went through 20 s ago."""
    card = await lost(api, garden)
    garden.backdate(card, seconds=40)
    garden.gateway.land()
    at = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=20)
    garden.pull(card)["merged_at"] = at.isoformat()
    return card, at


async def _by_view(api, card: Card) -> None:
    assert (await view(api, card))["state"] == "merged"


async def _by_press(api, card: Card) -> None:
    response = await press(api, card)
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "merged"


async def _by_follow(api, card: Card) -> None:
    await merging().follow()


async def _by_live(api, card: Card) -> None:
    await live(api, card)


FINDERS = [_by_view, _by_press, _by_follow, _by_live]


def found_late(garden: Garden, card: Card, at: datetime) -> None:
    [event] = garden.events_of("merged_here")
    assert (event["item_id"], event["at"]) == (card.uuid, at)
    detail = event["detail"]
    assert (detail["repo"].lower(), detail["number"]) == (garden.repo, card.number)
    assert (detail["sha"], detail["head_sha"], detail["base"]) == (MERGE_SHA, card.head, "main")


@pytest.mark.parametrize("first", FINDERS, ids=["view", "second_press", "follow", "live"])
async def test_a_merge_that_lands_late_is_recorded_once_with_githubs_time(api, garden, first):
    card, at = await landed_late(api, garden)
    await first(api, card)
    found_late(garden, card, at)
    for again in FINDERS:
        await again(api, card)
    found_late(garden, card, at)
    assert len(garden.gateway.merges) == 1


async def test_a_late_merge_found_by_everything_at_once_is_recorded_once(api, garden):
    card, at = await landed_late(api, garden)
    await asyncio.gather(*(find(api, card) for find in FINDERS))
    found_late(garden, card, at)


@pytest.mark.parametrize("find", FINDERS, ids=["view", "second_press", "follow", "live"])
async def test_a_merge_that_lands_late_settles_the_last_job_of_its_chain(api, garden, find):
    card, _ = await landed_late(api, garden)
    garden.worker_job(card)
    chain = garden.chains[card.uuid]
    chain.append(chain[0] | {"id": uuid.uuid4(), "parent_id": chain[0]["id"]})
    await find(api, card)
    assert garden.outcomes == [(chain[1]["id"], {"ci_state": "merged"})]


async def test_a_merge_that_landed_late_is_followed_like_any_other(api, garden):
    card, _ = await landed_late(api, garden)
    deployed(garden, "live")
    await merging().follow()
    await merging().follow()
    assert words(garden, card) == ["went_live"]


@pytest.mark.parametrize("minutes, found", [(50, 1), (70, 0)], ids=["50_min", "70_min"])
async def test_follow_looks_at_marks_of_the_last_hour(api, garden, minutes, found):
    card = garden.ready()
    garden.sent(card, minutes * MINUTE)
    garden.gateway.merge_it(garden.repo, card.number)
    await merging().follow()
    assert len(garden.events_of("merged_here")) == found
    await view(api, card)
    assert len(garden.events_of("merged_here")) == 1


@pytest.mark.parametrize(
    "spoil, blocked",
    [
        (_failing, "sending"),
        (_running, "sending"),
        (_conflict, "sending"),
        (_changes, "sending"),
        (_draft, "draft"),
        (_closed, "closed"),
    ],
    ids=["failing", "running", "conflict", "changes", "draft", "closed"],
)
async def test_sending_comes_before_every_reason_but_draft_and_closed(api, garden, spoil, blocked):
    card = await lost(api, garden)
    spoil(garden, card)
    assert (await view(api, card))["blocked"] == blocked


async def test_the_merge_call_is_given_40_seconds(api, garden):
    assert (await press(api, garden.ready())).status_code == 200
    assert [limit for method, _, limit in garden.gateway.timeouts if method == "PUT"] == [40]


async def test_the_reads_before_a_merge_get_15_seconds_in_all(api, garden):
    card = garden.ready()
    reads = []

    def stall(method: str, path: str) -> float:
        if method != "GET":
            return 0
        reads.append(path)
        return 10 if len(reads) == 1 else 3600

    garden.gateway.stall = stall
    started = time.monotonic()
    response = await asyncio.wait_for(press(api, card), 20)
    assert time.monotonic() - started < 17
    refusal(response, 502, "not_merged")
    assert garden.gateway.merges == []
    nothing_merged(garden, card)


async def test_the_answer_after_a_merge_does_not_wait_for_a_slow_view(api, garden):
    card = garden.ready()
    garden.gateway.stall = lambda method, path: (
        3600 if method == "GET" and garden.gateway.merges else 0
    )
    started = time.monotonic()
    response = await asyncio.wait_for(press(api, card), 20)
    assert time.monotonic() - started < 7
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "merged"
    assert response.json()["live"]["state"] == "waiting"
    recorded_once(garden, card)
    assert garden.item(card.uuid)["status"] == "done"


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
    await view(api, card)
    await merging().follow()
    assert garden.events_of("merged_here") == []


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
    again = await undo(api, card)
    assert (again.status_code, again.json()["card_id"]) == (200, made["card_id"]), again.text
    assert len(garden.gateway.reverts) == 1


def take_backs(garden: Garden) -> list[dict]:
    return [i for i in garden.items if i["title"].startswith("Take back")]


async def test_the_revert_is_asked_for_before_the_card_is_filed(api, garden):
    card = garden.ready()
    await merged_by_press(api, garden, card)
    filed = []

    async def look():
        filed.append(len(take_backs(garden)))

    garden.gateway.before_revert = look
    assert (await undo(api, card)).status_code == 201
    assert filed == [0]


async def test_an_undo_whose_answer_was_lost_ends_with_one_revert_and_one_card(api, garden):
    card = garden.ready()
    await merged_by_press(api, garden, card)
    garden.gateway.on_revert = "lost"
    first = await undo(api, card)
    assert first.status_code in (201, 502), first.text
    if first.status_code == 502:
        assert take_backs(garden) == []
        assert garden.events_of("undo_opened") == []
    garden.gateway.on_revert = "ok"
    second = await undo(api, card)
    assert second.status_code in (200, 201), second.text
    third = await undo(api, card)
    assert third.status_code == 200, third.text
    [made] = take_backs(garden)
    assert second.json()["card_id"] == third.json()["card_id"] == f"item:{made['id']}"
    assert garden.gateway.opened == [made["pr_number"]]
    assert len(garden.events_of("undo_opened", card.uuid)) == 1
    assert len(garden.events_of("undoes", made["id"])) == 1


@pytest.mark.parametrize("kind", ["undo_opened", "undoes"])
async def test_a_failure_while_filing_the_undo_leaves_nothing_half_done(api, garden, kind):
    card = garden.ready()
    await merged_by_press(api, garden, card)
    garden.fail_on = kind
    try:
        status = (await undo(api, card)).status_code
    except RuntimeError:
        status = 500
    assert status >= 500
    assert take_backs(garden) == []
    assert garden.events_of("undo_opened") == []
    assert garden.events_of("undoes") == []
    response = await undo(api, card)
    assert response.status_code == 201, response.text
    [made] = take_backs(garden)
    assert garden.gateway.opened == [made["pr_number"]]


async def test_two_undo_presses_at_once_make_one_card(api, garden):
    card = garden.ready()
    await merged_by_press(api, garden, card)
    answers = await asyncio.gather(undo(api, card), undo(api, card))
    assert sorted(a.status_code for a in answers) == [200, 201], [a.text for a in answers]
    assert len(garden.gateway.reverts) == 1
    assert len(take_backs(garden)) == 1


@pytest.mark.parametrize("status", ["dismissed", "parked", "stale"])
async def test_an_undo_card_that_was_put_away_comes_back(api, garden, status):
    card = garden.ready()
    await merged_by_press(api, garden, card)
    first = await undo(api, card)
    assert first.status_code == 201, first.text
    [made] = take_backs(garden)
    made["status"] = status
    again = await undo(api, card)
    assert again.status_code == 200, again.text
    assert again.json()["card_id"] == first.json()["card_id"]
    assert [c["status"] for c in take_backs(garden)] == ["new"]
    assert len(garden.gateway.reverts) == 1
    assert len(garden.events_of("undo_opened")) == 1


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
    deployed(garden, "live")
    await merging().follow()
    assert (await view(api, card))["live"]["state"] == "none"
    assert (await live(api, card))["live"]["state"] == "none"
    assert words(garden, card) == ["no_deploy"]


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


async def test_a_merge_older_than_seven_days_is_not_asked_about(garden):
    card = garden.ready()
    garden.merged(card, 8 * DAY)
    deployed(garden, "live")
    await merging().follow()
    assert words(garden, card) == []
    assert asked_about_the_merge(garden) == 0


async def test_every_merge_is_followed_for_seven_days(garden):
    card = garden.ready()
    garden.merged(card, 6 * DAY)
    deployed(garden, "live")
    await merging().follow()
    assert words(garden, card) == ["went_live"]


async def test_following_on_day_five_turns_not_live_into_went_live(api, garden):
    card = did_not_go_live(garden, 5 * DAY)
    deployed(garden, "live")
    await merging().follow()
    assert words(garden, card) == ["not_live", "went_live"]
    assert (await board_card(card))["not_live"] is False
    assert card.id not in await waits_on(garden)
    assert (await view(api, card))["live"]["state"] == "live"


async def no_deploy_yet(api, garden) -> Card:
    """A merge in a repo that goes live by itself, for which no deploy showed in ten minutes."""
    card = garden.ready(step=garden.project("garden"))
    await merged_by_press(api, garden, card)
    garden.age(card, minutes=12)
    await merging().follow()
    assert words(garden, card) == ["no_deploy"]
    return card


@pytest.mark.parametrize(
    "end, word", [("live", "went_live"), ("failed", "not_live")], ids=["live", "failed"]
)
async def test_a_deploy_that_starts_after_no_deploy_is_still_followed(api, garden, end, word):
    card = await no_deploy_yet(api, garden)
    deployed(garden, "running")
    await merging().follow()
    assert words(garden, card) == ["no_deploy"]
    deployed(garden, end, LOG if end == "failed" else None)
    await merging().follow()
    await merging().follow()
    assert words(garden, card) == ["no_deploy", word]
    assert (await view(api, card))["live"]["state"] == end
    assert (await live(api, card))["live"]["state"] == end
    assert (card.id in await waits_on(garden)) is (end == "failed")


async def test_a_late_deploy_that_failed_and_then_worked_ends_live(api, garden):
    card = await no_deploy_yet(api, garden)
    deployed(garden, "failed", LOG)
    await merging().follow()
    deployed(garden, "live")
    await merging().follow()
    assert words(garden, card) == ["no_deploy", "not_live", "went_live"]
    assert (await view(api, card))["live"]["state"] == "live"
    assert (await live(api, card))["live"]["state"] == "live"
    assert card.id not in await waits_on(garden)


@pytest.mark.parametrize(
    "older, newer, state",
    [
        ("no_deploy", "not_live", "failed"),
        ("not_live", "went_live", "live"),
        ("no_deploy", "went_live", "live"),
        ("went_live", "not_live", "live"),
    ],
    ids=["then_failed", "failed_then_live", "then_live", "live_then_an_older_failure"],
)
async def test_live_wins_and_else_the_newest_word_on_every_page(api, garden, older, newer, state):
    card = garden.ready(step=garden.project("garden"))
    garden.merged(card, 3 * DAY)
    for word, ago in ((older, 2 * DAY), (newer, DAY)):
        detail = {"not_live": {"url": LOG}, "went_live": {"at": datetime.now(UTC).isoformat()}}
        garden.happened(card, word, ago, **detail.get(word, {}))
    garden.gateway.deploy = None
    assert (await view(api, card))["live"]["state"] == state
    assert (await live(api, card))["live"]["state"] == state
    assert (await board_card(card))["not_live"] is (state == "failed")


async def test_a_merge_taken_back_before_any_word_no_longer_waits_to_go_live(api, garden):
    card = garden.ready()
    garden.merged(card, HOUR)
    garden.gateway.deploy = None
    response = await undo(api, card)
    assert response.status_code == 201, response.text
    assert (await view(api, card))["live"]["state"] == "waiting"
    made = response.json()
    [row] = take_backs(garden)
    await merged_by_press(
        api, garden, Card(made["card_id"], row["id"], made["number"], made["head_sha"])
    )
    assert (await view(api, card))["live"]["state"] == "none"


async def test_a_merge_whose_undo_is_still_open_is_followed(api, garden):
    card = did_not_go_live(garden)
    assert (await undo(api, card)).status_code == 201
    deployed(garden, "live")
    await merging().follow()
    assert words(garden, card) == ["not_live", "went_live"]


@pytest.mark.parametrize("where", ["console", "github"])
async def test_a_merge_that_was_taken_back_is_not_followed_once_its_undo_merged(api, garden, where):
    card = did_not_go_live(garden)
    response = await undo(api, card)
    assert response.status_code == 201, response.text
    made = response.json()
    [row] = take_backs(garden)
    back = Card(made["card_id"], row["id"], made["number"], made["head_sha"])
    if where == "console":
        await merged_by_press(api, garden, back)
    else:
        garden.snaps[(garden.repo, back.number)] = garden.snaps[(garden.repo, card.number)] | {
            "number": back.number,
            "head_sha": back.head,
        }
        garden.merged(back, MINUTE, here=False)
    deployed(garden, "live")
    await merging().follow()
    await view(api, card)
    await live(api, card)
    await merging().follow()
    assert words(garden, card) == ["not_live"]
    assert (await board_card(card))["not_live"] is False


async def live(api, card: Card) -> dict:
    response = await api.get(f"/board/{card.id}/merge/live")
    assert response.status_code == 200, response.text
    return response.json()


def close_the_board(monkeypatch) -> None:
    shut = AsyncMock(side_effect=AssertionError("the board was read"))
    for owner, name in ((service, "cards"), (service, "read"), (service.store, "items")):
        monkeypatch.setattr(owner, name, shut)


async def test_live_reads_no_board_and_makes_one_gateway_call(api, garden, monkeypatch):
    card = garden.ready()
    await merged_by_press(api, garden, card)
    close_the_board(monkeypatch)
    garden.gateway.calls.clear()
    waiting = {"state": "waiting", "at": None, "url": None}
    assert await live(api, card) == {"live": waiting, "undo": None}
    [(method, path, query, _)] = garden.gateway.calls
    assert (method, path.rsplit("/", 1)[-1]) == ("GET", "deploys")
    assert query == {"sha": MERGE_SHA, "branch": "main"}
    assert words(garden, card) == []

    at = deployed(garden, "live")
    garden.gateway.calls.clear()
    found = (await live(api, card))["live"]
    assert found["state"] == "live"
    assert same_moment(found["at"], at)
    assert len(garden.gateway.calls) == 1
    assert words(garden, card) == ["went_live"]

    garden.gateway.calls.clear()
    assert (await live(api, card))["live"]["state"] == "live"
    assert len(garden.gateway.calls) <= 1
    assert all(path.endswith("/deploys") for _, path, _, _ in garden.gateway.calls)
    assert words(garden, card) == ["went_live"]


async def test_live_records_a_failed_deploy_on_the_way(api, garden):
    card = garden.ready()
    await merged_by_press(api, garden, card)
    deployed(garden, "failed", LOG)
    assert (await live(api, card))["live"] == {"state": "failed", "at": None, "url": LOG}
    assert words(garden, card) == ["not_live"]


async def test_live_names_the_undo_from_the_cards_events(api, garden, monkeypatch):
    card = garden.ready()
    await merged_by_press(api, garden, card)
    made = (await undo(api, card)).json()["card_id"]
    close_the_board(monkeypatch)
    assert (await live(api, card))["undo"] == made


async def test_live_is_still_waiting_when_the_deploys_cannot_be_read(api, garden):
    card = garden.ready()
    await merged_by_press(api, garden, card)
    garden.gateway.deploy = None
    assert (await live(api, card))["live"]["state"] == "waiting"
    assert words(garden, card) == []


@pytest.mark.parametrize("merged", [False, True], ids=["open", "merged_elsewhere"])
async def test_live_without_a_merge_made_here_answers_as_the_view_does(api, garden, merged):
    card = garden.ready()
    if merged:
        garden.merged(card, here=False)
    found = await view(api, card)
    assert await live(api, card) == {"live": found["live"], "undo": found["undo"]}
    assert marks(garden, card) == []


async def test_a_merged_view_shows_the_snapshots_checks_and_asks_no_ci(api, garden):
    card = garden.ready()
    await merged_by_press(api, garden, card)
    garden.snaps[(garden.repo, card.number)]["checks"] = {
        "state": "failing",
        "passed": 6,
        "total": 7,
        "runs": [{"name": "tests", "conclusion": "failure"}],
    }
    garden.gateway.calls.clear()
    found = await view(api, card)
    assert found["checks"] == {"state": "failing", "passed": 6, "total": 7, "failed": ["tests"]}
    assert garden.gateway.made("GET", "/ci") == []


async def test_a_press_asks_no_ci_once_the_merge_is_made(api, garden):
    card = garden.ready()
    await merged_by_press(api, garden, card)
    sent = next(i for i, call in enumerate(garden.gateway.calls) if call[0] == "PUT")
    assert [p for _, p, _, _ in garden.gateway.calls[sent + 1 :] if p.endswith("/ci")] == []


async def test_no_connection_is_held_while_github_is_asked(api, garden):
    card = garden.ready()
    await view(api, card)
    await merged_by_press(api, garden, card)
    await merging().follow()
    await view(api, card)
    await live(api, card)
    await undo(api, card)
    await undo(api, card)
    await lost(api, garden, garden.ready("other"))
    garden.gateway.land()
    await merging().follow()
    assert len(garden.gateway.merges) == 2
    assert len(garden.gateway.reverts) == 1
    assert garden.gateway.held == []


async def test_a_failed_read_for_by_hand_is_asked_again_after_five_minutes(garden, monkeypatch):
    real, ahead = time.monotonic, [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: real() + ahead[0])
    card = garden.ready()
    pr = dict(garden.pull(card))
    answer = garden.gateway.deploy | {"by_itself": False}

    async def flags(minutes_later: int) -> list[str]:
        ahead[0] += minutes_later * 60
        return await merging().snapshot_flags(garden.repo, card.number, pr)

    garden.gateway.deploy = None
    assert "by_hand" not in await flags(0)
    garden.gateway.deploy = answer
    assert "by_hand" not in await flags(4)
    assert len(garden.gateway.asked_deploys) == 1
    assert "by_hand" in await flags(2)
    assert len(garden.gateway.asked_deploys) == 2
    assert "by_hand" in await flags(6)
    assert len(garden.gateway.asked_deploys) == 2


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


async def test_a_project_with_a_change_that_did_not_go_live_waits_for_pryce(garden):
    card = did_not_go_live(garden)
    garden.card("later", str(garden.steps[0]["id"]))
    [found] = [p for p in await projects.list_projects() if p["slug"] == "garden"]
    assert found["lines"]["group"] == "you"
    assert (found["lines"]["next"]["act"], found["lines"]["next"]["card_id"]) == ("merge", card.id)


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
