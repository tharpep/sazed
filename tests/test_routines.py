"""Routines over HTTP, with the store in memory."""

import uuid
from dataclasses import replace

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
        old = kept.get(routine_id)
        new = to(old)
        kept[routine_id] = replace(new, rev=old.rev + 1) if old and new != old else new

    monkeypatch.setattr(store, "running", running)
    monkeypatch.setattr(store, "change", change)
    return kept


@pytest.fixture
def client():
    return TestClient(app)


def _save(client, key=ONE, draft=SHEETS, day=DAY, **changes):
    return client.put(f"/routines/{key}", json={"day": day, **draft, **changes})


def _tap(client, verb, next_day, key=ONE, rev=1, **more):
    body = {"day": DAY, "rev": rev, "next": next_day, **more}
    return client.post(f"/routines/{key}/{verb}", json=body)


def _undo(client, rev, key=ONE):
    return client.post(f"/routines/{key}/undo", json={"day": DAY, "rev": rev})


def _plain(resp):
    return [{k: v for k, v in r.items() if k != "rev"} for r in resp.json()["routines"]]


def test_a_saved_routine_answers_in_the_shape_the_console_reads(client):
    resp = _save(client)
    assert resp.status_code == 200
    assert resp.json() == {
        "routines": [
            {
                "id": ONE,
                **SHEETS,
                "next": "2026-12-28",
                "gaps": [],
                "ticked_today": False,
                "rev": 1,
            }
        ]
    }
    assert client.get("/routines", params={"day": DAY}).json() == resp.json()


def test_saving_the_same_new_routine_twice_keeps_one(client, rows):
    assert _save(client).json() == _save(client).json()
    assert len(rows) == 1


def test_a_tick_and_its_undo(client):
    before = _plain(_save(client))
    ticked = _tap(client, "done", "2026-12-28").json()["routines"][0]
    assert (ticked["last_done"], ticked["next"], ticked["gaps"]) == (DAY, "2027-01-12", [15])
    assert ticked["ticked_today"] is True
    assert _plain(_undo(client, 2)) == before
    assert _undo(client, 3).status_code == 409


def test_a_tap_from_an_old_screen_is_a_409_and_changes_nothing(client, rows):
    _save(client, TWO, BINS)
    assert _tap(client, "done", "2026-12-30", TWO).status_code == 200
    kept = dict(rows)
    for verb in ("done", "skip", "stop"):
        assert _tap(client, verb, "2026-12-30", TWO).status_code == 409
        assert _tap(client, verb, "2026-12-30", TWO, rev=2).status_code == 409
    assert rows == kept


def test_a_second_tap_is_refused_when_the_first_left_the_date_where_it_was(client, rows):
    _save(client, last_done="2026-12-20")
    _tap(client, "later", "2027-01-03", on="2027-01-12")
    ticked = _tap(client, "done", "2027-01-12", rev=2).json()["routines"][0]
    assert ticked["next"] == "2027-01-12"
    assert _tap(client, "done", "2027-01-12", rev=2).status_code == 409
    assert _undo(client, 3).json()["routines"][0]["last_done"] == "2026-12-20"


def test_an_old_edit_form_cannot_wipe_a_newer_tick(client, rows):
    _save(client)
    _tap(client, "done", "2026-12-28")
    kept = dict(rows)
    assert _save(client, title="Sheets", rev=1).status_code == 409
    assert _save(client).status_code == 409
    assert rows == kept
    renamed = _save(client, title="Sheets", last_done=DAY, rev=2).json()["routines"][0]
    assert (renamed["title"], renamed["next"], renamed["ticked_today"]) == (
        "Sheets",
        "2027-01-12",
        True,
    )


def test_an_old_undo_line_cannot_reverse_a_later_tap(client, rows):
    _save(client, TWO, BINS)
    _tap(client, "done", "2026-12-30", TWO)
    _tap(client, "stop", "2027-01-06", TWO, rev=2)
    kept = dict(rows)
    assert _undo(client, 2, TWO).status_code == 409
    assert rows == kept


def test_an_edit_of_a_routine_that_is_not_there_is_404(client, rows):
    assert _save(client, rev=1).status_code == 404
    assert rows == {}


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
    assert _tap(client, "later", "2027-01-02", rev=2, on=DAY).status_code == 422
    assert _tap(client, "later", "2026-12-30", TWO, on="2027-01-02").status_code == 422


def test_a_stopped_routine_leaves_the_list_and_comes_back_whole(client):
    before = _plain(_save(client))
    assert _tap(client, "stop", "2026-12-28").json() == {"routines": []}
    assert _save(client, title="Again", rev=2).status_code == 409
    assert _tap(client, "done", "2026-12-28", rev=2).status_code == 409
    assert _plain(_undo(client, 2)) == before


def test_an_unknown_routine_is_404(client):
    assert _tap(client, "done", DAY).status_code == 404
    assert _undo(client, 1).status_code == 404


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
