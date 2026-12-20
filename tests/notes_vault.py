"""A stand-in notes service behind the gateway's /vault routes, for tests that file a note."""

import hashlib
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
ORIGINAL = "set up the nas"
FILED_HEADER = "---\nfiled_from: {source}\n---\n"
FILED_PATH = STORED["path"]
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
        return self.respond(request)

    def respond(self, request: httpx.Request) -> httpx.Response:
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


def version_of(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


class StatefulVault(FakeVault):
    """Keeps its notes: /vault/file moves one under its topic and /vault/unfile moves it back."""

    def __init__(self, notes: dict[str, str] | None = None) -> None:
        super().__init__()
        self.notes = {SOURCE: ORIGINAL} if notes is None else dict(notes)
        self.filed_from: dict[str, str] = {}
        self.unfile_error: Exception | None = None
        self.unfile_reply: httpx.Response | None = None

    def respond(self, request: httpx.Request) -> httpx.Response:
        route = (request.method, request.url.path)
        if route == ("GET", "/vault/note"):
            return self._note(request.url.params["path"])
        if route == ("GET", "/vault/notes"):
            return self._listing(request.url.params.get("folder", ""))
        if route == ("POST", "/vault/file"):
            return self._file(json.loads(request.content))
        if route == ("POST", "/vault/unfile"):
            return self._unfile(json.loads(request.content))
        return super().respond(request)

    def _note(self, path: str) -> httpx.Response:
        if path not in self.notes:
            return httpx.Response(404, json={"detail": f"no note at {path}"})
        text = self.notes[path]
        return httpx.Response(200, json={"path": path, "text": text, "version": version_of(text)})

    def _listing(self, folder: str) -> httpx.Response:
        found = [{"path": p} for p in sorted(self.notes) if p.startswith(f"{folder}/")]
        return httpx.Response(200, json={"notes": found, "total": len(found)})

    def _file(self, body: dict) -> httpx.Response:
        if self.file_error is not None:
            raise self.file_error
        if self.file_reply is not None:
            return self.file_reply
        source = body["path"]
        if source not in self.notes:
            return httpx.Response(404, json={"detail": f"no note at {source}"})
        filed = f"{body['topic']}/{source.rsplit('/', 1)[-1]}"
        self.notes[filed] = FILED_HEADER.format(source=source) + self.notes.pop(source)
        self.filed_from[filed] = source
        reply = {
            "path": filed,
            "topic": body["topic"],
            "from": source,
            "version": version_of(self.notes[filed]),
        }
        return httpx.Response(200, json=reply)

    def _unfile(self, body: dict) -> httpx.Response:
        if self.unfile_error is not None:
            raise self.unfile_error
        if self.unfile_reply is not None:
            return self.unfile_reply
        path, inbox = body["path"], self.filed_from.get(body["path"])
        if path not in self.notes or inbox is None:
            return httpx.Response(403, json={"detail": f"no note at {path}"})
        if version_of(self.notes[path]) != body["version"]:
            return httpx.Response(409, json={"detail": f"{path} changed since it was filed"})
        if inbox in self.notes:
            return httpx.Response(409, json={"detail": f"{inbox} is taken now"})
        restored = self.notes.pop(path).removeprefix(FILED_HEADER.format(source=inbox))
        self.notes[inbox] = restored
        del self.filed_from[path]
        reply = {"path": inbox, "from": path, "version": version_of(restored)}
        return httpx.Response(200, json=reply)

    def unfile_posts(self) -> list[httpx.Request]:
        return [r for r in self.requests if (r.method, r.url.path) == ("POST", "/vault/unfile")]


def install(monkeypatch, fake: FakeVault | None = None) -> FakeVault:
    """Route the notes client and the gateway tools to one FakeVault; the model filer is stubbed."""
    fake = fake or FakeVault()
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
