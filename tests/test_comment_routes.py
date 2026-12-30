"""Project comment routes without Postgres: the key, the limits, and what an empty database says.

The rules that need rows are in tests/db/test_project_comments.py.
"""

import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio

from app import db
from app.config import settings
from app.main import app
from app.routers import board

KEY = "s3cret-key"
CID = uuid.uuid4()
LIST = "/board/projects/ghost/comments"
ONE = f"/board/comments/{CID}"
ANSWER = f"{ONE}/answer"

ON = {"kind": "part", "id": "place", "name": "Places"}
NEW = {"on": ON, "text": "Why is this one here?", "reader": "sazed"}
REPLY = {"by": "session one", "answer": "It holds the pins.", "state": "done"}
ROUTES = [
    ("GET", LIST, None),
    ("POST", LIST, NEW),
    ("PATCH", ONE, {"closed": True}),
    ("POST", ANSWER, REPLY),
]
ROUTE_IDS = ["list", "post", "patch", "answer"]


class NoRows:
    """A database with nothing in it, as a pool and as a connection."""

    async def fetch(self, *args):
        return []

    async def fetchrow(self, *args):
        return None

    async def fetchval(self, *args):
        return None

    async def execute(self, *args):
        return "UPDATE 0"

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        yield self


@pytest_asyncio.fixture
async def api(monkeypatch):
    """The real app, keyed, over an empty database."""
    monkeypatch.setattr(settings, "api_key", KEY)
    monkeypatch.setattr(db, "_pool", NoRows())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", headers={"X-API-Key": KEY}
    ) as client:
        yield client


def assert_missing_row(response: httpx.Response) -> None:
    """A 404 from the comment route itself, not from a path nothing serves."""
    assert response.status_code == 404, response.text
    assert response.json()["detail"] != "Not Found"


@pytest.mark.parametrize("headers", [{"X-API-Key": ""}, {"X-API-Key": "wrong"}])
@pytest.mark.parametrize(("method", "path", "body"), ROUTES, ids=ROUTE_IDS)
async def test_every_comment_route_is_behind_the_api_key(api, method, path, body, headers):
    response = await api.request(method, path, json=body, headers=headers)
    assert response.status_code == 401


@pytest.mark.parametrize(("method", "path", "body"), ROUTES, ids=ROUTE_IDS)
async def test_every_comment_route_is_served_and_404s_what_does_not_exist(api, method, path, body):
    assert_missing_row(await api.request(method, path, json=body))


async def test_a_comment_route_takes_the_key_as_a_bearer_token_like_the_board(api):
    headers = {"X-API-Key": "", "Authorization": f"Bearer {KEY}"}
    assert_missing_row(await api.get(LIST, headers=headers))


async def test_the_card_route_still_answers_beside_the_comment_routes(api):
    card = {"id": f"item:{CID}", "title": "Oil the gate"}
    with patch.object(board.service, "card", AsyncMock(return_value=card)):
        response = await api.get(f"/board/item:{CID}")
    assert (response.status_code, response.json()) == (200, card)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"text": "Why?", "reader": "sazed"},
        {"on": ON, "reader": "sazed"},
        {"on": ON, "text": "Why?"},
        NEW | {"on": {"id": "place", "name": "Places"}},
        NEW | {"on": {"kind": "part", "name": "Places"}},
        NEW | {"on": {"kind": "part", "id": "place"}},
        NEW | {"on": ON | {"kind": "card"}},
        NEW | {"reader": "pryce"},
        NEW | {"text": ""},
        NEW | {"text": "a" * 2001},
        NEW | {"text": "a\x00b"},
        NEW | {"on": ON | {"name": "a\x00b"}},
        NEW | {"on": {"kind": "project", "id": "another", "name": "Another"}},
        NEW | {"id": "not-a-uuid"},
    ],
    ids=[
        "nothing",
        "no on",
        "no text",
        "no reader",
        "no kind",
        "no id",
        "no name",
        "a kind a comment can't be on",
        "a reader that is neither",
        "empty text",
        "text over 2,000",
        "a NUL in the text",
        "a NUL in the name",
        "a project that is not this one",
        "an id that is not a uuid",
    ],
)
async def test_a_badly_formed_comment_is_422(api, body):
    assert (await api.post(LIST, json=body)).status_code == 422


@pytest.mark.parametrize("text", ["a", "a" * 2000], ids=["1 character", "2,000 characters"])
async def test_a_comments_text_at_its_limits_gets_past_validation(api, text):
    assert_missing_row(await api.post(LIST, json=NEW | {"text": text}))


@pytest.mark.parametrize("kind", ["part", "step", "past", "project"])
async def test_each_thing_a_comment_can_be_on_gets_past_validation(api, kind):
    on = ON | {"kind": kind} | ({"id": "ghost"} if kind == "project" else {})
    assert_missing_row(await api.post(LIST, json=NEW | {"on": on}))


@pytest.mark.parametrize(
    "body",
    [
        {"text": ""},
        {"text": "a" * 2001},
        {"picked": "a" * 201},
        {"reader": "pryce"},
        {"closed": "perhaps"},
        {},
        {"picked": "a\x00b"},
    ],
    ids=[
        "empty text",
        "text over 2,000",
        "a pick over 200",
        "a reader that is neither",
        "closed is not a yes or no",
        "nothing",
        "a NUL in the pick",
    ],
)
async def test_a_badly_formed_change_is_422(api, body):
    assert (await api.patch(ONE, json=body)).status_code == 422


@pytest.mark.parametrize(
    "body", [{"picked": "a" * 200}, {"text": "a" * 2000}], ids=["a pick of 200", "text of 2,000"]
)
async def test_a_change_at_its_limits_gets_past_validation(api, body):
    assert_missing_row(await api.patch(ONE, json=body))


@pytest.mark.parametrize(
    "body",
    [
        {k: v for k, v in REPLY.items() if k != "by"},
        {k: v for k, v in REPLY.items() if k != "answer"},
        {k: v for k, v in REPLY.items() if k != "state"},
        REPLY | {"state": "sent"},
        REPLY | {"state": "kept"},
        REPLY | {"state": "reading"},
        REPLY | {"state": "working"},
        REPLY | {"state": "closed"},
        REPLY | {"state": "asks", "choices": ["a", "b", "c", "d", "e"]},
        REPLY | {"state": "asks", "choices": ["a" * 61]},
        REPLY | {"state": "asks", "choices": "yes"},
        REPLY | {"state": "asks", "choices": ["a\x00b"]},
        REPLY | {"state": "done", "choices": ["Keep"]},
    ],
    ids=[
        "no by",
        "no answer",
        "no state",
        "sent",
        "kept",
        "reading",
        "working",
        "closed",
        "five choices",
        "a choice over 60",
        "choices that are not a list",
        "a NUL in a choice",
        "choices without a question",
    ],
)
async def test_a_badly_formed_answer_is_422(api, body):
    assert (await api.post(ANSWER, json=body)).status_code == 422


@pytest.mark.parametrize("state", ["done", "asks", "failed"])
async def test_each_state_an_answer_may_set_gets_past_validation(api, state):
    assert_missing_row(await api.post(ANSWER, json=REPLY | {"state": state}))


async def test_four_choices_of_60_get_past_validation(api):
    body = REPLY | {"state": "asks", "choices": [letter * 60 for letter in "abcd"]}
    assert_missing_row(await api.post(ANSWER, json=body))
