import anthropic
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.notes.client import NotesError
from app.notes.filing import FilerError, FilerUsage, Filing, NothingToFile
from app.routers import notes


@pytest.fixture(autouse=True)
def looks(monkeypatch):
    made = []

    def look_soon():
        made.append(1)

    monkeypatch.setattr(notes, "look_soon", look_soon)
    return made


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(notes.router)
    return TestClient(app)


def _filing(**kw) -> Filing:
    base = {
        "topic": "Cooking",
        "new_topic": False,
        "kind": "idea",
        "reason": "It is a recipe.",
        "by_tag": False,
    }
    return Filing(**{**base, **kw})


def test_model_filing_returns_fields_and_usage(client, monkeypatch):
    async def fake(text, topics, projects=()):
        return _filing(), FilerUsage(120, 30, 0.0004)

    monkeypatch.setattr(notes, "file_text", fake)
    resp = client.post("/filer/try", json={"text": "try miso soup"})
    assert resp.status_code == 200
    assert resp.json() == {
        "topic": "Cooking",
        "new_topic": False,
        "kind": "idea",
        "reason": "It is a recipe.",
        "by_tag": False,
        "filer": "6",
        "usage": {"input_tokens": 120, "output_tokens": 30, "cost_usd": 0.0004},
    }


def test_tag_filing_has_null_usage(client, monkeypatch):
    async def fake(text, topics, projects=()):
        return _filing(topic="Gym", kind=None, by_tag=True, new_topic=True), None

    monkeypatch.setattr(notes, "file_text", fake)
    body = client.post("/filer/try", json={"text": "squats #gym"}).json()
    assert body["usage"] is None
    assert body["by_tag"] is True
    assert body["kind"] is None


def test_topics_are_passed_through(client, monkeypatch):
    seen = {}

    async def fake(text, topics, projects=()):
        seen["args"] = (text, topics)
        return _filing(), None

    monkeypatch.setattr(notes, "file_text", fake)
    client.post("/filer/try", json={"text": "hello", "topics": {"Cooking": 3, "Gym": 1}})
    assert seen["args"] == ("hello", {"Cooking": 3, "Gym": 1})


def test_projects_default_to_the_board_and_can_be_given(client, monkeypatch):
    seen = []

    async def fake(text, topics, projects=()):
        seen.append(projects)
        return _filing(), None

    async def board():
        return ["Finance", "Homelab services"]

    monkeypatch.setattr(notes, "file_text", fake)
    monkeypatch.setattr(notes, "project_topics", board)
    client.post("/filer/try", json={"text": "hello"})
    client.post("/filer/try", json={"text": "hello", "projects": []})
    assert seen == [["Finance", "Homelab services"], []]


def test_topics_default_to_empty(client, monkeypatch):
    seen = {}

    async def fake(text, topics, projects=()):
        seen["topics"] = topics
        return _filing(), None

    monkeypatch.setattr(notes, "file_text", fake)
    client.post("/filer/try", json={"text": "hello"})
    assert seen["topics"] == {}


def test_whitespace_text_is_400(client, monkeypatch):
    async def fake(text, topics, projects=()):
        raise AssertionError("file_text must not run")

    monkeypatch.setattr(notes, "file_text", fake)
    assert client.post("/filer/try", json={"text": "  \n\t "}).status_code == 400


def test_unreadable_answer_is_502(client, monkeypatch):
    async def fake(text, topics, projects=()):
        raise FilerError("answer is not JSON")

    monkeypatch.setattr(notes, "file_text", fake)
    resp = client.post("/filer/try", json={"text": "hello"})
    assert resp.status_code == 502
    assert resp.json()["detail"].startswith("The filer's answer could not be read")


def test_model_failure_is_502(client, monkeypatch):
    async def fake(text, topics, projects=()):
        raise anthropic.APIError(
            "boom", httpx.Request("POST", "https://api.anthropic.com"), body=None
        )

    monkeypatch.setattr(notes, "file_text", fake)
    resp = client.post("/filer/try", json={"text": "hello"})
    assert resp.status_code == 502
    assert resp.json()["detail"] == "The model call failed"


def test_empty_text_is_422(client):
    assert client.post("/filer/try", json={"text": ""}).status_code == 422


def test_too_many_topics_is_422(client):
    topics = {f"t{i}": 1 for i in range(201)}
    assert client.post("/filer/try", json={"text": "hi", "topics": topics}).status_code == 422


def test_route_is_mounted_in_main():
    from app.main import app

    assert "/notes/filer/try" in app.openapi()["paths"]


def _api_error() -> anthropic.APIError:
    return anthropic.APIError("boom", httpx.Request("POST", "https://api.anthropic.com"), body=None)


def test_file_returns_the_service_dict(client, monkeypatch):
    seen = []

    async def fake(path):
        seen.append(path)
        return {"path": "Cooking/miso.md", "from": path}

    monkeypatch.setattr(notes, "file_note", fake)
    resp = client.post("/file", json={"path": "inbox/miso.md"})
    assert resp.status_code == 200
    assert resp.json() == {"path": "Cooking/miso.md", "from": "inbox/miso.md"}
    assert seen == ["inbox/miso.md"]


_ERRORS = [
    (NotesError(403, "outside the vault"), 403, "outside the vault"),
    (NotesError(503, "vault unavailable"), 503, "vault unavailable"),
    (FilerError("bad json"), 502, "The filer's answer could not be read: bad json"),
    (_api_error(), 502, "The model call failed"),
]


def _post(client, monkeypatch, route, error):
    async def fake(*args):
        raise error

    monkeypatch.setattr(notes, "file_note" if route == "/file" else "sweep_once", fake)
    if route == "/file":
        return client.post(route, json={"path": "inbox/a.md"})
    return client.post(route)


def test_a_note_that_cannot_be_filed_still_has_its_links_opened(client, monkeypatch, looks):
    assert _post(client, monkeypatch, "/file", NothingToFile("x")).status_code == 400
    assert looks == [1]


def test_file_value_error_is_400(client, monkeypatch):
    resp = _post(client, monkeypatch, "/file", ValueError("only an inbox note can be filed"))
    assert resp.status_code == 400
    assert resp.json()["detail"] == "only an inbox note can be filed"


@pytest.mark.parametrize(("error", "status", "detail"), _ERRORS)
@pytest.mark.parametrize("route", ["/file", "/sweep"])
def test_errors_map_to_statuses(client, monkeypatch, route, error, status, detail):
    resp = _post(client, monkeypatch, route, error)
    assert resp.status_code == status
    assert resp.json()["detail"] == detail


def test_filing_a_note_then_opens_its_links(client, monkeypatch, looks):
    async def fake(path):
        assert looks == []
        return {"path": path}

    monkeypatch.setattr(notes, "file_note", fake)
    assert client.post("/file", json={"path": "inbox/a.md"}).json() == {"path": "inbox/a.md"}
    assert looks == [1]


def test_sweep_returns_the_service_dict(client, monkeypatch):
    async def fake():
        return {"seen": 1, "filed": [], "waiting": 1, "failed": 0, "model_down": True}

    monkeypatch.setattr(notes, "sweep_once", fake)
    resp = client.post("/sweep")
    assert resp.status_code == 200
    assert resp.json()["waiting"] == 1


@pytest.mark.parametrize("body", [{}, {"path": ""}, {"path": "x" * 301}])
def test_file_needs_a_path_of_1_to_300_characters(client, body):
    assert client.post("/file", json=body).status_code == 422


def test_image_only_text_is_a_400(client, monkeypatch):
    async def fake(text, topics, projects=()):
        raise NothingToFile("no text once image lines are dropped")

    monkeypatch.setattr(notes, "file_text", fake)
    resp = client.post("/filer/try", json={"text": "![](/attachments/2026-12/abcdefgh-1.webp)"})
    assert resp.status_code == 400
