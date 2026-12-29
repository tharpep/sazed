import asyncio
from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from app.agent import writer
from app.agent.loop import CONFIRMED
from app.automations.models import DEFAULT_TIMEZONE
from app.main import app as whole_app
from app.notes import saved as saved_notes
from app.notes.client import NotesError
from app.routers import phone

UNSURE = "I couldn't confirm that was saved. Check your notes before sending it again."

SAVED = {"path": "inbox/a.md", "captured": "2026-12-02T18:00:00Z"}

phone_app = FastAPI()
phone_app.include_router(phone.router)


@pytest.fixture(autouse=True)
def nothing_asked(monkeypatch):
    monkeypatch.setattr(phone, "_asking", None)


@pytest.fixture
def client():
    return TestClient(phone_app)


@pytest.fixture
def notes(monkeypatch):
    """Captures to answer with, in turn; the last one repeats."""
    seen = {"captured": [], "filed": [], "looks": 0, "answers": [SAVED]}

    async def capture(content, source, capture_id):
        seen["captured"].append((content, source, capture_id))
        answers = seen["answers"]
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def file_note(path):
        seen["filed"].append(path)

    def look_soon():
        seen["looks"] += 1

    monkeypatch.setattr(phone.client, "capture", capture)
    monkeypatch.setattr(saved_notes, "file_note", file_note)
    monkeypatch.setattr(saved_notes, "look_soon", look_soon)
    return seen


@pytest.fixture
def pushed(monkeypatch):
    sent = []

    async def notify_simple(kind, title, body, **kwargs):
        assert (kind, title, kwargs) == ("routine", "Sazed's answer", {"retry": True})
        sent.append(body)
        return True

    monkeypatch.setattr(phone.notices, "notify_simple", notify_simple)
    return sent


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
    ((content, source, _),) = notes["captured"]
    assert (content, source) == ("https://example.com", "iphone")
    assert notes["filed"] == ["inbox/a.md"]
    assert notes["looks"] == 1


@pytest.mark.parametrize(
    ("captured", "topic", "said"),
    [
        ("2026-12-02T18:00:00Z", "Games list", "December 2, under Games list."),
        ("2026-12-03T02:00:00Z", None, "December 2."),
        ("2025-06-09T18:00:00Z", "Games list", "June 9, 2025, under Games list."),
    ],
)
def test_a_link_saved_before_says_when_and_where(client, notes, monkeypatch, captured, topic, said):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 28, tzinfo=tz)

    monkeypatch.setattr(saved_notes, "datetime", Clock)
    notes["answers"] = [{**SAVED, "captured": captured, "topic": topic, "repeat": True}]
    resp = client.post("/note", json={"text": "https://example.com"})
    assert (resp.status_code, resp.text) == (200, f"You already saved this on {said}")
    assert (notes["filed"], notes["looks"]) == ([], 0)


def test_several_shared_items_become_one_note(client, notes):
    client.post("/note", json={"text": ["https://a.example", "https://b.example"]})
    assert notes["captured"][0][0] == "https://a.example\nhttps://b.example"


def test_a_failed_filing_still_says_saved(client, notes, monkeypatch):
    async def broken(path):
        raise RuntimeError("model down")

    monkeypatch.setattr(saved_notes, "file_note", broken)
    assert client.post("/note", json={"text": "x"}).text == "Saved to your notes."


def test_a_note_that_is_too_long_is_not_saved(client, notes):
    resp = client.post("/note", json={"text": "x" * (phone.NOTE_CHARS + 1)})
    assert (resp.status_code, resp.text) == (413, "Not saved: that is too long for one note.")
    assert notes["captured"] == []


def test_a_timeout_is_tried_again_as_the_same_note(client, notes):
    notes["answers"] = [NotesError(504, "timed out"), SAVED]
    assert client.post("/note", json={"text": "x"}).text == "Saved to your notes."
    first, second = notes["captured"]
    assert first == second
    assert notes["filed"] == ["inbox/a.md"]


def test_a_hanging_save_is_given_up_in_time_for_the_phone(client, monkeypatch):
    tries = []

    async def capture(*args, **kwargs):
        tries.append(1)
        await asyncio.sleep(30)

    assert phone.SAVE_TRIES * phone.SAVE_SECONDS < 60
    monkeypatch.setattr(phone, "SAVE_SECONDS", 0.01)
    monkeypatch.setattr(phone.client, "capture", capture)
    assert client.post("/note", json={"text": "x"}).text == UNSURE
    assert len(tries) == phone.SAVE_TRIES


def test_a_refusal_after_an_unknown_try_stays_unknown(client, notes):
    notes["answers"] = [NotesError(504, "timed out"), NotesError(409, "conflict")]
    assert client.post("/note", json={"text": "x"}).text == UNSURE


def test_two_shares_are_two_notes(client, notes):
    client.post("/note", json={"text": "x"})
    client.post("/note", json={"text": "x"})
    first, second = notes["captured"]
    assert first[2] != second[2]


@pytest.mark.parametrize(
    "failure", [NotesError(503, "http://internal/ refused"), KeyError("path"), ValueError("html")]
)
def test_an_unknown_outcome_never_claims_either_way(client, notes, failure):
    notes["answers"] = [failure]
    resp = client.post("/note", json={"text": "x"})
    assert (resp.status_code, resp.text) == (502, UNSURE)
    assert notes["filed"] == []


def test_a_refused_note_is_not_saved_and_not_retried(client, notes):
    notes["answers"] = [NotesError(403, "secret detail")]
    assert client.post("/note", json={"text": "x"}).text == "Not saved: your notes refused it."
    assert len(notes["captured"]) == 1


@pytest.mark.parametrize(
    "body",
    [b"", b"not json", b"[]", b"{}", b'{"text": null}', b'{"text": 5}', b'{"text": " "}',
     b'{"text": [null]}', b"\xff"],
)  # fmt: skip
@pytest.mark.parametrize(
    ("path", "says"),
    [("/note", "Not saved: no text was sent."), ("/ask", "I didn't hear a question.")],
)
def test_a_body_without_text_gets_a_sentence(client, notes, monkeypatch, body, path, says):
    asked = _answers(monkeypatch, "x")
    resp = client.post(path, content=body)
    assert (resp.status_code, resp.text) == (400, says)
    assert notes["captured"] == [] and asked == []


def test_a_question_runs_in_the_main_conversation_as_voice(client, monkeypatch):
    calls = _answers(monkeypatch, "It's sunny.")
    resp = client.post("/ask", json={"text": " weather? "})
    assert (resp.status_code, resp.text) == (200, "It's sunny.")
    assert calls == [((None, "weather?", "voice", DEFAULT_TIMEZONE), {"device": phone.DEVICE})]


OUTCOMES = [
    (CONFIRMED + '{"id": 1} | failed', 200, phone.CONFIRMED_ALOUD),
    ("", 200, phone.NO_ANSWER),
    (writer.ConversationBusy(), 409, phone.BUSY),
    (RuntimeError("secret detail"), 500, phone.FAILED),
]


@pytest.mark.parametrize(("result", "status", "says"), OUTCOMES)
def test_every_outcome_is_a_sentence(client, monkeypatch, result, status, says):
    _answers(monkeypatch, result)
    resp = client.post("/ask", json={"text": "q"})
    assert (resp.status_code, resp.text) == (status, says)


@pytest.mark.parametrize(("result", "says"), [("late", "late")] + [(r, s) for r, _, s in OUTCOMES])
async def test_a_slow_question_always_ends_on_the_phone(monkeypatch, pushed, result, says):
    finish = asyncio.Event()

    async def run_turn(*args, **kwargs):
        await finish.wait()
        if isinstance(result, Exception):
            raise result
        return "sid", result

    monkeypatch.setattr(phone, "run_turn", run_turn)
    monkeypatch.setattr(phone, "ANSWER_SECONDS", 0.01)
    async with AsyncClient(transport=ASGITransport(phone_app), base_url="http://t") as http:
        slow = await http.post("/ask", json={"text": "q"})
        assert (slow.status_code, slow.text) == (
            202,
            "I'm still working on that. I'll send the answer to your phone.",
        )
        second = await http.post("/ask", json={"text": "another"})
        assert (second.status_code, "last question" in second.text) == (409, True)
        assert pushed == []
        (late,) = phone._background
        finish.set()
        await late
        assert pushed == [says]
        monkeypatch.setattr(phone, "ANSWER_SECONDS", 5)
        assert "last question" not in (await http.post("/ask", json={"text": "third"})).text


@pytest.mark.parametrize("path", ["/phone/note", "/phone/ask"])
def test_both_routes_need_the_api_key(path, monkeypatch):
    monkeypatch.setattr("app.dependencies.settings.api_key", "k")
    assert TestClient(whole_app).post(path, json={"text": "x"}).status_code == 401
