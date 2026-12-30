"""The count routes' front door, which needs no database: the key, and what an open may say."""

import httpx
import pytest
import pytest_asyncio

from app import db
from app.config import settings
from app.main import app

KEY = "s3cret-key"
OPEN = {"page": "work:board", "device": "phone"}


@pytest_asyncio.fixture
async def api(monkeypatch):
    """The real app with no database, so a request that gets past validation can't pass quietly."""
    monkeypatch.setattr(settings, "api_key", KEY)
    monkeypatch.setattr(db, "_pool", None)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", headers={"X-API-Key": KEY}
    ) as client:
        yield client


@pytest.mark.parametrize(
    "page",
    [
        "",
        "Work:board",
        "work:Board",
        "work:",
        ":board",
        "work:board:today",
        "work_board",
        "work/board",
        "work:board2",
        "-work",
        " work:board",
        "work:board ",
        "work:board\n",
        "a" * 21,
        "work:" + "b" * 31,
        "https://example.test/private",
        7,
        None,
    ],
)
async def test_an_open_of_a_badly_shaped_page_is_422(api, page):
    response = await api.post("/use/opens", json={"page": page, "device": "phone"})
    assert response.status_code == 422


@pytest.mark.parametrize("device", ["", "tablet", "Phone", "iphone", "desktop", 7, None])
async def test_an_open_from_a_device_that_is_not_phone_pc_or_wall_is_422(api, device):
    response = await api.post("/use/opens", json={"page": "work:board", "device": device})
    assert response.status_code == 422


@pytest.mark.parametrize("body", [{}, {"page": "work:board"}, {"device": "phone"}])
async def test_an_open_needs_both_its_page_and_its_device(api, body):
    assert (await api.post("/use/opens", json=body)).status_code == 422


@pytest.mark.parametrize(("method", "path"), [("POST", "/use/opens"), ("GET", "/use")])
async def test_the_counts_are_behind_the_api_key(api, method, path):
    body = OPEN if method == "POST" else None
    response = await api.request(method, path, json=body, headers={"X-API-Key": "wrong"})
    assert response.status_code == 401
