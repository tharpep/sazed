import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agent import writer
from app.automations.models import DEFAULT_TIMEZONE
from app.main import app as whole_app
from app.notes.client import NotesError
from app.routers import phone


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(phone.router)
    return TestClient(app)


@pytest.fixture
def notes(monkeypatch):
    seen = {"captured": [], "filed": []}

    async def capture(content, source):
        seen["captured"].append((content, source))
        return "inbox/a.md"

    async def file_note(path):
        seen["filed"].append(path)

    monkeypatch.setattr(phone.client, "capture", capture)
    monkeypatch.setattr(phone, "file_note", file_note)
    return seen


def _answers(monkeypatch, result):
    calls = []

    async def run_turn(*args, **kwargs):
        calls.append((args, kwargs))
        if isinstance(result, Exception):
            raise result
        return "sid", result

    monkeypatch.setattr(phone, "run_turn", run_turn)
    return calls


def test_a_note_is_saved_then_filed(client, notes):
    resp = client.post("/note", json={"text": "  https://example.com  "})
    assert (resp.status_code, resp.text) == (200, "Saved to your notes.")
    assert resp.headers["content-type"].startswith("text/plain")
    assert notes == {"captured": [("https://example.com", "iphone")], "filed": ["inbox/a.md"]}


def test_a_failed_filing_still_says_saved(client, notes, monkeypatch):
    async def broken(path):
        raise RuntimeError("model down")

    monkeypatch.setattr(phone, "file_note", broken)
    assert client.post("/note", json={"text": "x"}).text == "Saved to your notes."


@pytest.mark.parametrize(
    ("text", "status"),
    [("", 400), (" \n", 400), ("x" * (phone.NOTE_CHARS + 1), 413)],
    ids=["empty", "blank", "too-long"],
)
def test_a_note_that_cannot_be_saved_says_so(client, notes, text, status):
    resp = client.post("/note", json={"text": text})
    assert resp.status_code == status
    assert resp.text.startswith("Not saved")
    assert notes["captured"] == []


def test_a_notes_outage_says_not_saved_and_files_nothing(client, notes, monkeypatch):
    async def down(content, source):
        raise NotesError(503, "http://internal/ refused")

    monkeypatch.setattr(phone.client, "capture", down)
    resp = client.post("/note", json={"text": "x"})
    assert resp.status_code == 502
    assert resp.text == "Not saved: your notes can't be reached right now."
    assert notes["filed"] == []


def test_a_question_runs_in_the_main_conversation_as_voice(client, monkeypatch):
    calls = _answers(monkeypatch, "It's sunny.")
    resp = client.post("/ask", json={"text": " weather? "})
    assert (resp.status_code, resp.text) == (200, "It's sunny.")
    assert calls == [((None, "weather?", "voice", DEFAULT_TIMEZONE), {"device": phone.DEVICE})]


@pytest.mark.parametrize(
    ("result", "status", "says"),
    [
        ("", 200, "don't have an answer"),
        (writer.ConversationBusy(), 409, "still busy"),
        (RuntimeError("secret detail"), 500, "Something went wrong"),
    ],
)
def test_every_outcome_is_a_sentence(client, monkeypatch, result, status, says):
    _answers(monkeypatch, result)
    resp = client.post("/ask", json={"text": "q"})
    assert resp.status_code == status
    assert says in resp.text
    assert "secret detail" not in resp.text


def test_an_empty_question_never_reaches_the_model(client, monkeypatch):
    calls = _answers(monkeypatch, "x")
    assert client.post("/ask", json={"text": " "}).status_code == 400
    assert calls == []


async def test_a_slow_answer_keeps_running_after_the_reply(monkeypatch):
    finish = asyncio.Event()
    finished = []

    async def run_turn(*args, **kwargs):
        await finish.wait()
        finished.append(True)
        return "sid", "late"

    monkeypatch.setattr(phone, "run_turn", run_turn)
    monkeypatch.setattr(phone, "ANSWER_SECONDS", 0.01)
    resp = await phone.ask(phone.PhoneText(text="q"))
    assert resp.status_code == 202
    assert b"answer will be in Chat" in resp.body
    (turn,) = phone._answering
    finish.set()
    await turn
    assert finished == [True]


@pytest.mark.parametrize("path", ["/phone/note", "/phone/ask"])
def test_both_routes_need_the_api_key(path, monkeypatch):
    monkeypatch.setattr("app.dependencies.settings.api_key", "k")
    assert TestClient(whole_app).post(path, json={"text": "x"}).status_code == 401
