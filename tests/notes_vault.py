"""A stand-in notes service behind the gateway's /vault routes, for tests that file a note."""

import json

import httpx

from app.agent import tools
from app.config import settings
from app.notes import client as notes_client
from app.notes import service
from app.notes.filing import FilerUsage, Filing

SOURCE = "inbox/a.md"
STORED = {"path": "Homelab/a.md", "topic": "Homelab", "from": SOURCE}
FILING = Filing(
    topic="Homelab", new_topic=False, kind="idea", reason="Names the server.", by_tag=False
)
FILE_BODY = {
    "path": SOURCE,
    "topic": "Homelab",
    "reason": "Names the server.",
    "kind": "idea",
    "filer": "6",
    "image_text": "",
}


class FakeVault:
    """Answers the three /vault routes the filer uses and keeps every request it saw."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.file_error: Exception | None = None
        self.file_reply: httpx.Response | None = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        route = (request.method, request.url.path)
        if route == ("GET", "/vault/note"):
            return httpx.Response(
                200, json={"path": SOURCE, "text": "set up the nas", "version": "v1"}
            )
        if route == ("GET", "/vault/topics"):
            return httpx.Response(
                200, json={"topics": [{"name": "Homelab", "count": 4}], "unfiled": 1}
            )
        if route == ("POST", "/vault/file"):
            if self.file_error is not None:
                raise self.file_error
            return self.file_reply or httpx.Response(200, json=STORED)
        return httpx.Response(404, json={"detail": f"no route {route}"})

    def posts(self) -> list[httpx.Request]:
        return [r for r in self.requests if (r.method, r.url.path) == ("POST", "/vault/file")]

    def posted_bodies(self) -> list[dict]:
        return [json.loads(r.content) for r in self.posts()]


def install(monkeypatch) -> FakeVault:
    """Route the notes client and the gateway tools to one FakeVault; the model filer is stubbed."""
    fake = FakeVault()
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake.handle))

    async def file_text(text, names, projects=(), **kwargs):
        return FILING, FilerUsage(100, 20, 0.001)

    async def no_projects():
        return []

    monkeypatch.setattr(settings, "gateway_url", "http://gateway.test")
    monkeypatch.setattr(tools, "get_client", lambda: http)
    monkeypatch.setattr(notes_client, "get_client", lambda: http)
    monkeypatch.setattr(service, "file_text", file_text)
    monkeypatch.setattr(service, "project_topics", no_projects)
    monkeypatch.setattr(service, "_images_unread", {})
    tools.clear_tool_cache()
    return fake
