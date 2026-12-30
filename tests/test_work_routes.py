"""What the /work routes refuse before reading anything, on the real app with no database."""

import httpx
import pytest

from app.config import settings
from app.main import app

CARD = "item:00000000-0000-4000-8000-000000000000"


@pytest.fixture
async def http(monkeypatch):
    monkeypatch.setattr(settings, "api_key", "")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/work/ids/0123abcd", None),
        ("POST", "/work/start", {"project": "garden"}),
        ("POST", "/work/finish", {"card": CARD, "outcome": "shipped"}),
    ],
)
async def test_every_work_route_needs_the_key(http, monkeypatch, method, path, body):
    monkeypatch.setattr(settings, "api_key", "s3cret-key")
    assert (await http.request(method, path, json=body)).status_code == 401


@pytest.mark.parametrize(
    "short",
    ["abc", "0123abc", "0123abcde", "0123ABCD", "zzzzzzzz", "0123abc_", "0123abc%25"],
)
async def test_a_short_id_of_the_wrong_shape_is_refused(http, short):
    assert (await http.get(f"/work/ids/{short}")).status_code == 422


@pytest.mark.parametrize("body", [{}, {"session": "walk-1", "branch": "feature/gate"}])
async def test_a_start_names_a_project_a_repo_or_a_card(http, body):
    assert (await http.post("/work/start", json=body)).status_code == 422


async def test_a_session_label_is_at_most_80_characters(http):
    body = {"project": "garden", "session": "w" * 81}
    assert (await http.post("/work/start", json=body)).status_code == 422


@pytest.mark.parametrize(
    "body",
    [
        {"card": CARD},
        {"outcome": "shipped"},
        {"card": CARD, "outcome": "finished"},
    ],
)
async def test_a_finish_names_a_card_and_a_known_outcome(http, body):
    assert (await http.post("/work/finish", json=body)).status_code == 422
