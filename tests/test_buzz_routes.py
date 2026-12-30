"""The buzz routes over HTTP with an empty store, and the subjects Sazed sends with a notice."""

import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

from app import db, notices
from app.automations import runner
from app.board import service as board
from app.config import settings
from app.jobs import ci_watch, service
from app.main import app
from app.sessions import quiet
from app.sessions import store as sessions_store
from tests.test_quiet_session_alert import Board

NY = ZoneInfo("America/New_York")
NOON = datetime(2026, 12, 29, 12, 0, tzinfo=NY)
KEY = "s3cret-key"
UNKNOWN = str(uuid.UUID(int=404))
JOB = uuid.UUID(int=7)
CARD = uuid.UUID(int=8)
AUTO = uuid.UUID(int=9)
PR = "pr:tharpep/sazed#3"
NOTICE = {
    "kind": "run_failed",
    "subjects": ["automation:1"],
    "level": None,
    "title": "Brief failed",
    "message": "boom",
    "refs": {},
    "url": None,
}
KIND_FIELDS = {
    "id",
    "name",
    "group",
    "on",
    "when",
    "muted_at",
    "repeats",
    "at_night",
    "can_mute",
}


class EmptyStore:
    """A database with nothing in it, noting each thing asked of it."""

    def __init__(self) -> None:
        self.used: list[tuple] = []

    async def fetch(self, *args):
        self.used.append(args)
        return []

    async def fetchrow(self, *args):
        self.used.append(args)
        return None

    async def fetchval(self, *args):
        self.used.append(args)
        return None

    async def execute(self, *args):
        self.used.append(args)
        return "UPDATE 0"

    def acquire(self):
        return _Held(self)

    def transaction(self):
        return _Held(self)


class _Held:
    def __init__(self, store: EmptyStore) -> None:
        self.store = store

    async def __aenter__(self):
        return self.store

    async def __aexit__(self, *exc):
        return False


@pytest.fixture
def store(monkeypatch) -> EmptyStore:
    monkeypatch.setattr(settings, "api_key", "")
    empty = EmptyStore()
    monkeypatch.setattr(db, "_pool", empty)
    return empty


@pytest.fixture
def clock(monkeypatch) -> list[datetime]:
    """The time the routes see; set clock[0] to move it."""
    from app.buzzes import service as buzzes

    now = [NOON]
    monkeypatch.setattr(buzzes, "now", lambda: now[0])
    return now


@pytest.fixture
def client(store, clock) -> TestClient:
    return TestClient(app)


def test_an_empty_week_answers_empty_lists_and_every_kind(client):
    resp = client.get("/buzzes")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"quiet_until", "waiting", "buzzed", "held", "kinds"}
    assert (body["waiting"], body["buzzed"], body["held"]) == ([], [], [])
    assert len(body["kinds"]) == 16
    assert all(set(kind) == KIND_FIELDS for kind in body["kinds"])


def test_a_kind_is_sent_with_its_settings_and_text(client):
    kinds = {k["id"]: k for k in client.get("/buzzes").json()["kinds"]}
    assert kinds["service_down"] == {
        "id": "service_down",
        "name": "A service is down",
        "group": "broke",
        "on": True,
        "when": "Every time, day or night",
        "muted_at": None,
        "repeats": None,
        "at_night": True,
        "can_mute": False,
    }
    assert (kinds["job_done"]["on"], kinds["job_done"]["when"]) == (False, "Waits in Held back")
    assert kinds["run_failed"]["repeats"] == "worse"


@pytest.mark.parametrize(
    ("hour", "minute", "until"),
    [(22, 59, None), (23, 0, "07:00"), (6, 59, "07:00"), (7, 0, None)],
)
def test_quiet_until_is_given_only_while_quiet(client, clock, hour, minute, until):
    clock[0] = NOON.replace(hour=hour, minute=minute)
    assert client.get("/buzzes").json()["quiet_until"] == until


def test_going_to_an_unknown_buzz_is_404(client, store):
    resp = client.get(f"/buzzes/{UNKNOWN}/go", follow_redirects=False)
    assert resp.status_code == 404
    assert store.used, "the store was never asked, so no route answered"


@pytest.mark.parametrize("method", ["POST", "DELETE"])
def test_correcting_an_unknown_buzz_is_404(client, store, method):
    assert client.request(method, f"/buzzes/{UNKNOWN}/correct").status_code == 404
    assert store.used, "the store was never asked, so no route answered"


def test_changing_an_unknown_kind_is_404(client):
    assert client.patch("/buzzes/kinds/nonsense", json={"on": False}).status_code == 404


@pytest.mark.parametrize("kind_id", ["question", "app_down", "bill"])
@pytest.mark.parametrize("repeats", ["worse", "daily"])
def test_a_repeat_rule_on_a_kind_with_none_is_422(client, kind_id, repeats):
    assert client.patch(f"/buzzes/kinds/{kind_id}", json={"repeats": repeats}).status_code == 422


@pytest.mark.parametrize(
    "body",
    [{"repeats": "weekly"}, {"on": "maybe"}, {"at_night": "later"}, {"muted": "maybe"}],
    ids=str,
)
def test_a_bad_kind_change_is_422_and_stores_nothing(client, store, body):
    assert client.patch("/buzzes/kinds/run_failed", json=body).status_code == 422
    assert store.used == []


@pytest.mark.parametrize(
    "body",
    [
        {k: v for k, v in NOTICE.items() if k != "kind"},
        {k: v for k, v in NOTICE.items() if k != "title"},
        NOTICE | {"subjects": "automation:1"},
        NOTICE | {"level": "high"},
        NOTICE | {"refs": ["a"]},
    ],
    ids=["no kind", "no title", "subjects not a list", "level not a number", "refs a list"],
)
def test_a_bad_notice_is_422_and_stores_nothing(client, store, body):
    assert client.post("/buzzes/decide", json=body).status_code == 422
    assert store.used == []


@pytest.mark.parametrize(
    "body",
    [
        {"subject": "automation:1"},
        {"kinds": ["run_failed"]},
        {"kinds": "run_failed", "subject": "automation:1"},
    ],
    ids=["no kinds", "no subject", "kinds not a list"],
)
def test_a_bad_clear_is_422_and_stores_nothing(client, store, body):
    assert client.post("/buzzes/clear", json=body).status_code == 422
    assert store.used == []


def test_main_mounts_exactly_the_buzz_routes():
    mounted = {
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        if path.startswith("/buzzes")
        for method in operations
    }
    named = {(m, p.replace("{kind_id}", "{id}").replace("{buzz_id}", "{id}")) for m, p in mounted}
    assert named == {
        ("GET", "/buzzes"),
        ("POST", "/buzzes/decide"),
        ("POST", "/buzzes/clear"),
        ("GET", "/buzzes/{id}/go"),
        ("POST", "/buzzes/{id}/unsent"),
        ("POST", "/buzzes/{id}/opened"),
        ("POST", "/buzzes/{id}/correct"),
        ("DELETE", "/buzzes/{id}/correct"),
        ("PATCH", "/buzzes/kinds/{id}"),
    }


def test_every_buzz_route_needs_the_api_key(client, store, monkeypatch):
    monkeypatch.setattr(settings, "api_key", KEY)
    refused = [
        client.get("/buzzes"),
        client.post("/buzzes/decide", json=NOTICE),
        client.post("/buzzes/clear", json={"kinds": ["run_failed"], "subject": "x"}),
        client.get(f"/buzzes/{UNKNOWN}/go", follow_redirects=False),
        client.post(f"/buzzes/{UNKNOWN}/unsent"),
        client.post(f"/buzzes/{UNKNOWN}/opened"),
        client.post(f"/buzzes/{UNKNOWN}/correct"),
        client.delete(f"/buzzes/{UNKNOWN}/correct"),
        client.patch("/buzzes/kinds/run_failed", json={"on": False}),
    ]
    assert [r.status_code for r in refused] == [401] * 9
    assert store.used == []


@pytest.fixture
def posted(monkeypatch) -> list[dict]:
    """Every POST to the gateway's /notify, captured."""
    calls: list[dict] = []

    class FakeClient:
        async def post(self, url, json=None, headers=None, timeout=None):
            assert url == f"{settings.gateway_url}/notify"
            calls.append(json)
            return httpx.Response(200, json={"status": 1, "request": "r"})

    monkeypatch.setattr(notices, "get_client", lambda: FakeClient())
    return calls


@pytest.fixture
def card(monkeypatch):
    async def card_for_job(job_id):
        return CARD

    monkeypatch.setattr(service.store, "card_for_job", card_for_job)


def _job(status, params=None, **meta):
    return {
        "id": JOB,
        "kind": "code_task",
        "status": status,
        "title": "Fix it",
        "meta": meta,
        "params": {"repo": "tharpep/sazed"} | (params or {}),
        "result": "Done.",
        "error": "boom",
    }


async def test_notify_simple_passes_subjects_and_level(posted):
    assert await notices.notify_simple("run_failed", "T", "B", subjects=["automation:a"], level=85)
    assert posted == [
        {
            "kind": "run_failed",
            "title": "T",
            "message": "B",
            "refs": {},
            "subjects": ["automation:a"],
            "level": 85,
        }
    ]


@pytest.mark.parametrize(
    "job",
    [_job("needs_input", question="Which repo?"), _job("failed"), _job("timed_out")],
    ids=["a question", "failed", "timed out"],
)
async def test_a_job_notice_names_its_job(posted, card, job):
    await service._notify(job)
    (sent,) = posted
    assert f"job:{JOB}" in sent["subjects"]


async def test_a_draft_pr_notice_names_its_pull_request(posted, card):
    await service._notify(_job("succeeded", pr_url="u", pr_number=3, pr_draft=True))
    (sent,) = posted
    assert PR in sent["subjects"]


@pytest.mark.parametrize(
    ("ci_state", "params", "kind"),
    [
        ("success", None, "merge_call"),
        ("failure", {"ci_fix_attempt": ci_watch.MAX_FIX_ATTEMPTS}, "run_failed"),
    ],
    ids=["green", "still failing"],
)
async def test_a_ci_notice_names_its_pull_request(
    posted, card, monkeypatch, ci_state, params, kind
):
    async def pr(repo, n):
        return {"state": "open"}

    async def ci(repo, sha):
        return {"state": ci_state, "runs": []}

    async def nothing(*args):
        return None

    monkeypatch.setattr(ci_watch, "pull_request", pr)
    monkeypatch.setattr(ci_watch, "_ci", ci)
    monkeypatch.setattr(ci_watch, "_settle", nothing)
    monkeypatch.setattr(ci_watch, "_record_failure", nothing)
    await ci_watch._check(_job("succeeded", params, pr_number=3, pr_url="u", head_sha="abc"))
    (sent,) = posted
    assert sent["kind"] == kind
    assert PR in sent["subjects"]


async def test_a_failed_automation_notice_names_its_automation(posted, monkeypatch):
    async def finish_run(run_id, status, **kw):
        return None

    async def call(action):
        raise RuntimeError("gateway down")

    monkeypatch.setattr(runner.store, "finish_run", finish_run)
    monkeypatch.setattr(runner, "_run_gateway_call", call)
    monkeypatch.setattr(settings, "automation_alerts", True)
    automation = {
        "id": AUTO,
        "name": "Morning brief",
        "outputs": {},
        "action": {"type": "gateway_call", "method": "GET", "path": "/x"},
    }
    await runner._execute(automation, uuid.uuid4())
    (sent,) = posted
    assert sent["kind"] == "run_failed"
    assert f"automation:{AUTO}" in sent["subjects"]


async def test_a_quiet_session_is_its_own_kind_and_names_its_session(posted, monkeypatch):
    on_file = Board()
    monkeypatch.setattr(sessions_store, "recent", on_file.recent)
    monkeypatch.setattr(board, "read", on_file.read)
    monkeypatch.setattr(quiet, "_alerted", {})
    await quiet.alert_once()
    (sent,) = posted
    assert sent["kind"] == "session_quiet"
    assert sent["subjects"] == [f"session:{on_file.sessions[0]['session_id']}"]
