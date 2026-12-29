"""Home's swapped priorities over HTTP, with the store in memory."""

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.home import store
from app.main import app

DAY = "2026-12-29"
NEXT_DAY = "2026-12-30"
NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
KEY = "s3cret-key"


class FakeStore:
    """home_swaps as a list, with the rules of store.py."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.calls: list[str] = []

    @staticmethod
    def _out(row: dict[str, Any]) -> dict[str, Any]:
        return {k: row[k] for k in ("id", "out_key", "in_key", "at")}

    def _day(self, day: date) -> list[dict[str, Any]]:
        return sorted((r for r in self.rows if r["day"] == day), key=lambda r: (r["at"], r["id"]))

    async def day_swaps(self, day: date) -> list[dict[str, Any]]:
        self.calls.append("day_swaps")
        return [self._out(r) for r in self._day(day)]

    async def add(self, day: date, out_key: str, in_key: str) -> dict[str, Any] | None:
        self.calls.append("add")
        for row in self._day(day):
            if (row["out_key"], row["in_key"]) == (out_key, in_key):
                return self._out(row)
            if row["out_key"] == out_key or row["in_key"] == in_key:
                return None
        at = NOW + timedelta(seconds=len(self.rows))
        row = {"id": uuid.uuid4(), "day": day, "out_key": out_key, "in_key": in_key, "at": at}
        self.rows.append(row)
        return self._out(row)

    async def undo(self, swap_id: uuid.UUID) -> str:
        self.calls.append("undo")
        row = next((r for r in self.rows if r["id"] == swap_id), None)
        if row is None:
            return "missing"
        if self._day(row["day"])[-1] is not row:
            return "older"
        self.rows.remove(row)
        return "undone"


@pytest.fixture(autouse=True)
def swaps(monkeypatch) -> FakeStore:
    monkeypatch.setattr(settings, "api_key", "")
    fake = FakeStore()
    for name in ("day_swaps", "add", "undo"):
        monkeypatch.setattr(store, name, getattr(fake, name))
    return fake


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _post(client, out_key="task:1", in_key="task:2", day=DAY):
    return client.post("/home/swaps", json={"day": day, "out_key": out_key, "in_key": in_key})


def _day(client, day=DAY):
    return client.get("/home/swaps", params={"day": day})


def test_a_day_with_no_swaps_answers_an_empty_list(client):
    resp = _day(client)
    assert resp.status_code == 200
    assert resp.json() == {"day": DAY, "swaps": []}


def test_a_stored_swap_answers_its_id_keys_and_time(client, swaps):
    resp = _post(client, "event:abc", f"item:{uuid.UUID(int=7)}")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"id", "out_key", "in_key", "at"}
    assert uuid.UUID(body["id"]) == swaps.rows[0]["id"]
    assert (body["out_key"], body["in_key"]) == ("event:abc", f"item:{uuid.UUID(int=7)}")
    assert datetime.fromisoformat(body["at"]) == swaps.rows[0]["at"]
    assert swaps.rows[0]["day"] == date(2026, 12, 29)


def test_a_day_lists_its_swaps_in_the_stored_order(client):
    first = _post(client, "task:1", "task:2").json()
    second = _post(client, "task:2", "task:3").json()
    _post(client, "task:1", "task:4", day=NEXT_DAY)
    assert _day(client).json() == {"day": DAY, "swaps": [first, second]}


def test_an_undo_answers_204_with_no_body(client, swaps):
    swap_id = _post(client).json()["id"]
    resp = client.delete(f"/home/swaps/{swap_id}")
    assert (resp.status_code, resp.content) == (204, b"")
    assert swaps.rows == []


def test_a_repeat_answers_the_stored_swap(client, swaps):
    first = _post(client)
    again = _post(client)
    assert (again.status_code, again.json()) == (200, first.json())
    assert len(swaps.rows) == 1


def test_the_same_out_key_with_another_in_key_is_409(client, swaps):
    _post(client, "task:1", "task:2")
    assert _post(client, "task:1", "task:3").status_code == 409
    assert [r["in_key"] for r in swaps.rows] == ["task:2"]


def test_two_priorities_swapped_for_the_same_one_is_409(client, swaps):
    _post(client, "task:1", "task:4")
    assert _post(client, "task:2", "task:4").status_code == 409
    assert [r["out_key"] for r in swaps.rows] == ["task:1"]


def test_undoing_an_older_swap_of_the_day_is_409(client, swaps):
    older = _post(client, "task:1", "task:2").json()["id"]
    _post(client, "task:2", "task:3")
    assert client.delete(f"/home/swaps/{older}").status_code == 409
    assert len(swaps.rows) == 2


def test_undoing_an_unknown_id_is_404(client):
    _post(client)
    assert client.delete(f"/home/swaps/{uuid.uuid4()}").status_code == 404


def test_equal_keys_are_422(client, swaps):
    assert _post(client, "task:1", "task:1").status_code == 422
    assert swaps.calls == []


@pytest.mark.parametrize("field", ["out_key", "in_key"])
@pytest.mark.parametrize(
    "value", ["", "x" * 201, "a\x00"], ids=["empty", "201 characters", "a null"]
)
def test_an_empty_or_very_long_key_is_422(client, swaps, field, value):
    assert _post(client, **{field: value}).status_code == 422
    assert swaps.calls == []


@pytest.mark.parametrize("field", ["out_key", "in_key"])
def test_a_key_of_200_characters_is_stored(client, swaps, field):
    resp = _post(client, **{field: "x" * 200})
    assert resp.status_code == 200
    assert resp.json()[field] == "x" * 200


@pytest.mark.parametrize("field", ["day", "out_key", "in_key"])
def test_a_body_without_one_of_its_fields_is_422(client, swaps, field):
    body = {"day": DAY, "out_key": "task:1", "in_key": "task:2"}
    del body[field]
    assert client.post("/home/swaps", json=body).status_code == 422
    assert swaps.calls == []


@pytest.mark.parametrize("day", ["", "today", "29-12-2026", "2026-13-01", "2026-02-30"])
def test_a_bad_day_is_422(client, swaps, day):
    assert _day(client, day).status_code == 422
    assert _post(client, day=day).status_code == 422
    assert swaps.calls == []


def test_listing_without_a_day_is_422(client, swaps):
    assert client.get("/home/swaps").status_code == 422
    assert swaps.calls == []


@pytest.mark.parametrize("swap_id", ["1", "not-a-uuid"])
def test_a_bad_id_is_422(client, swaps, swap_id):
    assert client.delete(f"/home/swaps/{swap_id}").status_code == 422
    assert swaps.calls == []


@pytest.mark.parametrize(
    "headers", [{}, {"X-API-Key": "wrong"}, {"Authorization": "Bearer wrong"}], ids=str
)
def test_every_route_needs_the_api_key_when_one_is_set(client, swaps, monkeypatch, headers):
    monkeypatch.setattr(settings, "api_key", KEY)
    body = {"day": DAY, "out_key": "task:1", "in_key": "task:2"}
    refused = [
        client.get("/home/swaps", params={"day": DAY}, headers=headers),
        client.post("/home/swaps", json=body, headers=headers),
        client.delete(f"/home/swaps/{uuid.uuid4()}", headers=headers),
    ]
    assert [r.status_code for r in refused] == [401, 401, 401]
    assert swaps.calls == []


@pytest.mark.parametrize("headers", [{"X-API-Key": KEY}, {"Authorization": f"Bearer {KEY}"}])
def test_the_api_key_opens_every_route(client, monkeypatch, headers):
    monkeypatch.setattr(settings, "api_key", KEY)
    body = {"day": DAY, "out_key": "task:1", "in_key": "task:2"}
    stored = client.post("/home/swaps", json=body, headers=headers)
    listed = client.get("/home/swaps", params={"day": DAY}, headers=headers)
    undone = client.delete(f"/home/swaps/{stored.json()['id']}", headers=headers)
    assert [r.status_code for r in (stored, listed, undone)] == [200, 200, 204]


def test_main_mounts_exactly_the_three_swap_routes():
    mounted = {
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        if path.startswith("/home")
        for method in operations
    }
    assert mounted == {
        ("GET", "/home/swaps"),
        ("POST", "/home/swaps"),
        ("DELETE", "/home/swaps/{swap_id}"),
    }
