"""POST /devices/note: an approved device adds a link or a picture with its own token."""

import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.devices import service
from app.notes import saved as saved_notes
from app.notes.client import NotesError
from app.routers import devices as router

TOKENS = {"good": "2026-12-05", "waiting": None}
CAPTURE_ID = str(uuid.uuid4())
LINK = {"capture_id": CAPTURE_ID, "url": "https://a.example/page?x=1"}
PICTURE = {"capture_id": CAPTURE_ID, "picture": "aGk="}
IMAGE = f"attachments/2026-12/{CAPTURE_ID}-1.png"


@pytest.fixture
def notes(monkeypatch):
    seen = {"attached": [], "captured": [], "filed": [], "answer": {"path": "inbox/a.md"}}

    async def by_token_hash(token_hash):
        for token, approved_at in TOKENS.items():
            if service.hash_token(token) == token_hash:
                return {"id": uuid.uuid4(), "approved_at": approved_at}
        return None

    async def attach(picture, capture_id, n=1):
        seen["attached"].append((picture, capture_id, n))
        if seen.get("attach_error"):
            raise seen["attach_error"]
        return IMAGE

    async def capture(content, source, capture_id):
        seen["captured"].append((content, source, capture_id))
        if isinstance(seen["answer"], Exception):
            raise seen["answer"]
        return seen["answer"]

    async def file_note(path):
        seen["filed"].append(path)

    monkeypatch.setattr(router.store, "by_token_hash", by_token_hash)
    monkeypatch.setattr(router.notes, "attach", attach)
    monkeypatch.setattr(router.notes, "capture", capture)
    monkeypatch.setattr(saved_notes, "file_note", file_note)
    monkeypatch.setattr(saved_notes, "look_soon", lambda: None)
    return seen


def _save(body, token="good"):
    app = FastAPI()
    app.include_router(router.token_router, prefix="/devices")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return TestClient(app).post("/devices/note", json=body, headers=headers)


def test_a_link_is_saved_then_filed(notes):
    resp = _save(LINK)
    assert (resp.status_code, resp.json()) == (201, {"path": "inbox/a.md", "first_saved": None})
    assert notes["captured"] == [(LINK["url"], "pc", CAPTURE_ID)]
    assert (notes["attached"], notes["filed"]) == ([], ["inbox/a.md"])


def test_a_picture_is_stored_under_the_same_capture_then_saved(notes):
    assert _save(PICTURE).status_code == 201
    assert notes["attached"] == [("aGk=", CAPTURE_ID, 1)]
    assert notes["captured"] == [(f"![](/{IMAGE})", "pc", CAPTURE_ID)]


def test_a_repeat_names_the_first_save_and_files_nothing(notes):
    notes["answer"] = {
        "path": "notes/games/a.md",
        "captured": "2025-12-02T18:00:00Z",
        "topic": "Games list",
        "repeat": True,
    }
    assert _save(LINK).json() == {
        "path": "notes/games/a.md",
        "first_saved": "December 2, 2025, under Games list",
    }
    assert notes["filed"] == []


@pytest.mark.parametrize(("token", "status"), [(None, 401), ("stolen", 401), ("waiting", 403)])
def test_only_an_approved_devices_token_saves(notes, token, status):
    assert _save(LINK, token).status_code == status
    assert (notes["attached"], notes["captured"]) == ([], [])


@pytest.mark.parametrize(
    "body",
    [
        {"url": LINK["url"]},
        {"capture_id": "x", "url": LINK["url"]},
        {"capture_id": CAPTURE_ID},
        LINK | PICTURE,
        LINK | {"url": ""},
        LINK | {"url": "file:///c:/a.txt"},
        LINK | {"url": "https://a.example/\n#tag more words"},
        LINK | {"url": "https://a.example/<https://b.example/y>"},
        LINK | {"url": "https://a.example/![](x)https://b.example/y"},
        LINK | {"url": "https://a.example/](https://b.example/y"},
        LINK | {"url": "https://a.example/" + "x" * router.NOTE_URL_MAX},
        PICTURE | {"picture": ""},
    ],
)
def test_anything_but_one_link_or_one_picture_is_refused(notes, body):
    assert _save(body).status_code == 422
    assert (notes["attached"], notes["captured"]) == ([], [])


def test_brackets_in_an_address_are_kept(notes):
    url = "https://a.example/list?filter[kind]=(new)"
    assert _save(LINK | {"url": url}).status_code == 201
    assert notes["captured"][0][0] == url


def test_a_picture_sent_again_after_a_failed_note_keeps_its_place(notes):
    notes["answer"] = NotesError(503, "down")
    assert _save(PICTURE).status_code == 503
    notes["answer"] = {"path": "inbox/a.md"}
    assert _save(PICTURE).status_code == 201
    assert notes["attached"] == [("aGk=", CAPTURE_ID, 1)] * 2
    assert notes["captured"] == [(f"![](/{IMAGE})", "pc", CAPTURE_ID)] * 2


@pytest.mark.parametrize(("notes_status", "status"), [(400, 422), (503, 503)])
def test_a_picture_that_was_not_stored_makes_no_note(notes, notes_status, status):
    notes["attach_error"] = NotesError(notes_status, "secret detail")
    assert _save(PICTURE).status_code == status
    assert notes["captured"] == []


@pytest.mark.parametrize(
    ("notes_status", "status"),
    [(s, 422) for s in (400, 409, 413, 422)] + [(s, 503) for s in (401, 403, 429, 502, 504)],
)
def test_a_save_worth_repeating_is_told_from_a_refusal(notes, notes_status, status):
    notes["answer"] = NotesError(notes_status, "secret detail")
    resp = _save(LINK)
    assert resp.status_code == status
    assert "secret detail" not in resp.text
    assert notes["filed"] == []
