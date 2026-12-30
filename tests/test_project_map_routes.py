"""The project map's routes and a card's `part`, without a database.

Interface under test: `projects.get_map(slug)` and `projects.save_map(slug, map, expected_version)`
raise plan_map.MapError with its own status, and the routes answer with it. The rules that need
rows (versions, an unknown part) are in tests/db/test_project_maps.py.
"""

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import db
from app.board import projects, service
from app.board.plan_map import MapError
from app.routers import backlog, board

MAP = {"parts": [{"id": "place", "name": "Places", "what": "Where things are"}], "links": []}
BODY = {
    "slug": "trail-map",
    "title": "Trail map",
    "summary": "",
    "version": 3,
    "saved_at": "2026-12-28T09:30:00+00:00",
    "map": MAP,
    "road": {"plan": None, "steps": []},
    "past": [],
    "cards": [],
    "problems": [],
}
URL = "/board/projects/trail-map/map"


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(board.router, prefix="/board")
    return TestClient(app)


def sent(mock: AsyncMock, *names: str) -> dict:
    """What a mock was awaited with, by name, however the caller passed it."""
    mock.assert_awaited_once()
    args, kwargs = mock.await_args
    return dict(zip(names, args, strict=False)) | kwargs


def test_the_get_route_answers_with_the_projects_map(client):
    get = AsyncMock(return_value=BODY)
    with patch.object(board.projects, "get_map", get):
        res = client.get(URL)
    assert (res.status_code, res.json()) == (200, BODY)
    assert sent(get, "slug") == {"slug": "trail-map"}


@pytest.mark.parametrize("version", [0, 3])
def test_the_put_route_saves_the_whole_map_and_answers_like_the_read(client, version):
    save = AsyncMock(return_value=BODY)
    with patch.object(board.projects, "save_map", save):
        res = client.put(URL, json={"map": MAP, "expected_version": version})
    assert (res.status_code, res.json()) == (200, BODY)
    assert sent(save, "slug", "map", "expected_version") == {
        "slug": "trail-map",
        "map": MAP,
        "expected_version": version,
    }


@pytest.mark.parametrize(
    "payload",
    [{"map": MAP}, {"expected_version": 1}, {}],
    ids=["no expected_version", "no map", "nothing"],
)
def test_the_put_route_needs_a_map_and_the_version_it_was_read_at(client, payload):
    save = AsyncMock(return_value=BODY)
    with patch.object(board.projects, "save_map", save):
        res = client.put(URL, json=payload)
    assert res.status_code == 422
    save.assert_not_awaited()


@pytest.mark.parametrize(
    ("method", "name", "status", "message"),
    [
        ("get", "get_map", 404, "no project 'trail-map'"),
        ("put", "save_map", 404, "no project 'trail-map'"),
        ("put", "save_map", 409, "the map moved to v4 since you read v3"),
        ("put", "save_map", 422, "part 'place' is in 'ghost', which does not exist"),
    ],
)
def test_the_routes_answer_with_each_errors_status_and_sentence(
    client, method, name, status, message
):
    failing = AsyncMock(side_effect=MapError(message, status))
    payload = {"json": {"map": MAP, "expected_version": 3}} if method == "put" else {}
    with patch.object(board.projects, name, failing):
        res = client.request(method.upper(), URL, **payload)
    assert res.status_code == status
    assert res.json()["detail"] == message


class NoRows:
    """A database with nothing in it."""

    async def fetch(self, *args):
        return []

    async def fetchrow(self, *args):
        return None

    async def fetchval(self, *args):
        return None

    async def execute(self, *args):
        return "UPDATE 0"


@pytest.mark.parametrize(
    "call",
    [
        lambda: projects.get_map("ghost"),
        lambda: projects.save_map("ghost", MAP, 0),
    ],
    ids=["read", "save"],
)
async def test_a_project_that_does_not_exist_is_a_404(monkeypatch, call):
    monkeypatch.setattr(db, "_pool", NoRows())
    with pytest.raises(MapError) as caught:
        await call()
    assert caught.value.status == 404
    assert "ghost" in str(caught.value)


@pytest.mark.parametrize(
    "model",
    [
        lambda **f: backlog.ItemCreate(type="planned", title="Oil the gate", **f),
        backlog.ItemUpdate,
    ],
    ids=["filing", "updating"],
)
def test_a_card_takes_a_part_that_is_a_string_or_null(model):
    assert model(part="place").part == "place"
    assert model(part=None).part is None
    with pytest.raises(ValidationError):
        model(part=7)


async def test_a_patch_with_a_null_part_clears_it():
    item_id = uuid.uuid4()
    row = {"id": item_id, "part": "place", "workstream_id": None, "plan_id": None}
    update = AsyncMock(return_value=row | {"part": None})
    with (
        patch.object(backlog.store, "update_item", update),
        patch.object(backlog.store, "get_item", AsyncMock(return_value=row)),
    ):
        await backlog.update_item(item_id, backlog.ItemUpdate(part=None))
    update.assert_awaited_once_with(item_id, part=None)


@pytest.mark.parametrize("part", ["place", None])
def test_a_card_read_carries_its_part(part):
    now = datetime.now(UTC)
    item = {
        "id": uuid.uuid4(), "type": "planned", "status": "shortlisted", "title": "Oil the gate",
        "repos": [], "effort": None, "impact": None, "rank": None, "opening": "",
        "job_id": None, "workstream_id": None, "plan_id": None, "plan_section": None,
        "plan_version": None, "part": part, "created_at": now, "updated_at": now,
        "decided_at": None, "session_label": None, "session_branch": None,
        "pr_repo": None, "pr_number": None,
    }  # fmt: skip
    assert service._item_card(item, [], {})["part"] == part
