"""Routines over HTTP, with the store in memory."""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.routines import store

DAY = "2026-12-29"
SHEETS = {
    "title": "Change the bed sheets",
    "rhythm": {"from": "done", "every": 2, "unit": "weeks"},
    "last_done": "2026-12-14",
}
BINS = {"title": "Bins", "rhythm": {"from": "weekday", "weekday": 3}, "last_done": None}
ONE = str(uuid.UUID(int=1))
TWO = str(uuid.UUID(int=2))


@pytest.fixture(autouse=True)
def rows(monkeypatch):
    monkeypatch.setattr(settings, "api_key", "")
    kept = {}

    async def running():
        return [(key, routine) for key, routine in kept.items() if not routine.stopped]

    async def change(routine_id, to):
        kept[routine_id] = to(kept.get(routine_id))

    monkeypatch.setattr(store, "running", running)
    monkeypatch.setattr(store, "change", change)
    return kept


@pytest.fixture
def client():
    return TestClient(app)


def _save(client, key=ONE, draft=SHEETS, day=DAY, **changes):
    return client.put(f"/routines/{key}", json={"day": day, **draft, **changes})


def _tap(client, verb, next_day, key=ONE, day=DAY, **more):
    return client.post(f"/routines/{key}/{verb}", json={"day": day, "next": next_day, **more})


def test_a_saved_routine_answers_in_the_shape_the_console_reads(client):
    resp = _save(client)
    assert resp.status_code == 200
    assert resp.json() == {
        "routines": [{"id": ONE, **SHEETS, "next": "2026-12-28", "gaps": [], "ticked_today": False}]
    }
    assert client.get("/routines", params={"day": DAY}).json() == resp.json()


def test_saving_the_same_new_routine_twice_keeps_one(client, rows):
    assert _save(client).json() == _save(client).json()
    assert len(rows) == 1


def test_a_tick_and_its_undo(client):
    before = _save(client).json()
    ticked = _tap(client, "done", "2026-12-28").json()["routines"][0]
    assert (ticked["last_done"], ticked["next"], ticked["gaps"]) == (DAY, "2027-01-12", [15])
    assert ticked["ticked_today"] is True
    assert client.post(f"/routines/{ONE}/undo", json={"day": DAY}).json() == before
    assert client.post(f"/routines/{ONE}/undo", json={"day": DAY}).status_code == 409


def test_a_tap_from_an_old_screen_is_a_409_and_changes_nothing(client, rows):
    _save(client, TWO, BINS)
    assert _tap(client, "done", "2026-12-30", TWO).status_code == 200
    kept = dict(rows)
    for verb in ("done", "skip", "stop"):
        assert _tap(client, verb, "2026-12-30", TWO).status_code == 409
    assert rows == kept


def test_a_missed_day_is_tapped_at_the_date_the_screen_shows(client):
    _save(client, TWO, BINS, day="2026-12-01")
    shown = client.get("/routines", params={"day": DAY}).json()["routines"][0]["next"]
    assert shown == "2026-12-30"
    skipped = _tap(client, "skip", shown, TWO).json()["routines"][0]
    assert (skipped["next"], skipped["last_done"]) == ("2027-01-06", None)


def test_later_moves_a_counted_routine_and_refuses_a_fixed_one(client):
    _save(client)
    _save(client, TWO, BINS)
    moved = _tap(client, "later", "2026-12-28", on="2027-01-02")
    assert moved.json()["routines"][0]["next"] == "2027-01-02"
    assert _tap(client, "later", "2027-01-02", on=DAY).status_code == 422
    assert _tap(client, "later", "2026-12-30", TWO, on="2027-01-02").status_code == 422


def test_a_stopped_routine_leaves_the_list_and_comes_back_whole(client):
    before = _save(client).json()
    assert _tap(client, "stop", "2026-12-28").json() == {"routines": []}
    assert _save(client, title="Again").status_code == 409
    assert _tap(client, "done", "2026-12-28").status_code == 409
    assert client.post(f"/routines/{ONE}/undo", json={"day": DAY}).json() == before


def test_an_unknown_routine_is_404(client):
    assert _tap(client, "done", DAY).status_code == 404
    assert client.post(f"/routines/{ONE}/undo", json={"day": DAY}).status_code == 404


@pytest.mark.parametrize(
    "changes",
    [
        {"title": "  "},
        {"title": "x" * 201},
        {"title": "a\x00b"},
        {"last_done": "2026-12-30"},
        {"last_done": "soon"},
        {"rhythm": {"from": "done", "every": 0, "unit": "weeks"}},
        {"next": DAY},
    ],
)
def test_a_bad_routine_is_422(client, rows, changes):
    assert _save(client, **changes).status_code == 422
    assert rows == {}


def test_a_verb_that_does_not_exist_is_422(client):
    _save(client)
    assert _tap(client, "erase", "2026-12-28").status_code == 422


def test_the_routes_need_the_api_key(client, monkeypatch):
    monkeypatch.setattr(settings, "api_key", "s3cret-key")
    assert client.get("/routines", params={"day": DAY}).status_code in (401, 403)
    assert _save(client).status_code in (401, 403)
