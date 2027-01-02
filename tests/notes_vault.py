"""A stand-in notes service behind the gateway's /vault routes, for tests that file a note."""

import asyncio
import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from app.agent import tools
from app.config import settings
from app.lists import facts as list_facts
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
    monkeypatch.setattr(service, "_filing", {})
    monkeypatch.setattr(service, "_put_failed", {})
    monkeypatch.setattr(service, "_taken", {})
    monkeypatch.setattr(service, "_starting", asyncio.Lock())
    monkeypatch.setattr(list_facts, "_tries", {})
    monkeypatch.setattr(list_facts, "_handed", {})
    monkeypatch.setattr(list_facts, "_unopened", set())
    tools.clear_tool_cache()
    return fake


ONE_LINK = re.compile(r"(?:\[[^\]]*\]\()?(https?://[^\s()]+)\)?")
TICK_STEPS = [{"name": "To do"}, {"name": "Ticked", "out": True}]
WORDS_PER_NOTE = 20
FACTS_PER_PAGE = 12
MODEL_USAGE = FilerUsage(300, 40, 0.002)


def url_of(text: str) -> str | None:
    found = ONE_LINK.fullmatch(text.strip())
    return found[1] if found else None


def item_id(text: str) -> str:
    return hashlib.sha256((url_of(text) or text.casefold()).encode()).hexdigest()[:20]


def web_page(title="A page", line="", words="words on the page", state="ok") -> dict:
    return {"state": state, "title": title, "line": line, "words": words, "picture": None}


def a_fact(label: str, kind: str = "words", **more) -> dict:
    key = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")
    return {"key": key, "label": label, "kind": kind, **more}


class ListVault(StatefulVault):
    """A StatefulVault with list notes, page records and the gateway's page opener."""

    def __init__(self, notes: dict[str, str] | None = None) -> None:
        super().__init__(notes)
        self.lists: list[dict] = []
        self.opens: dict[str, dict | Exception | int] = {}
        self.records: dict[str, dict] = {}
        self.off_lists: set[str] = set()
        self.marks: dict[str, dict] = {}
        self.archived: dict[tuple[str, str], tuple[str, str]] = {}
        self.refused: dict[tuple[str, str], int] = {}
        self.refused_facts: set[str] = set()
        self.due: list[dict] = []
        self.started: dict[str, dict[str, str]] = {}
        self.times: dict[str, str] = {}
        self.asks: list[dict] = []

    def saved_page(self, url: str, **page) -> None:
        self.opens[url] = web_page(**page)
        self.records[url] = {**web_page(**page), "facts": {}}

    def add_list(
        self, name, items=(), *, facts=(), steps=None, one="thing", many="things", away=False
    ) -> str:
        list_id = uuid.uuid4().hex[:12]
        self.lists.append(
            {
                "id": list_id,
                "path": f"notes/Lists/{list_id}.md",
                "name": name,
                "one": one,
                "many": many,
                "facts": [dict(f) for f in facts],
                "steps": steps,
                "away": away,
                "items": [self._item(text) for text in items],
                "landed": None,
            }
        )
        return list_id

    def list_named(self, list_id: str) -> dict:
        return next(found for found in self.lists if found["id"] == list_id)

    def posted(self, path: str) -> list[dict]:
        return [
            json.loads(r.content) for r in self.requests if (r.method, r.url.path) == ("POST", path)
        ]

    def writes(self) -> set[str]:
        return {r.url.path for r in self.requests if r.method != "GET"}

    @staticmethod
    def _item(text: str) -> dict:
        return {"id": item_id(text), "text": text, "step": 0, "typed": {}}

    def _looking(self, found: dict, record: dict | None) -> list[str]:
        if not record or not record.get("words"):
            return []
        asked = record["facts"]
        return [
            fact["key"]
            for fact in found["facts"]
            if not fact.get("off") and asked.get(fact["key"], {}).get("kind") != fact["kind"]
        ]

    def _shown_item(self, found: dict, item: dict) -> dict:
        url = url_of(item["text"])
        record = self.records.get(url) if url else None
        asked = record["facts"] if record else {}
        values = {
            fact["key"]: {"value": asked[fact["key"]]["value"], "by": "page"}
            for fact in found["facts"]
            if asked.get(fact["key"], {}).get("kind") == fact["kind"]
            and asked[fact["key"]]["value"] is not None
        }
        values.update({k: {"value": v, "by": "you"} for k, v in item["typed"].items()})
        state = None if url is None else "new" if record is None else "ok"
        if record and not record.get("words"):
            state = "unknown"
        return {
            "id": item["id"],
            "text": item["text"],
            "name": (record or {}).get("title") if url else item["text"],
            "url": url,
            "state": state,
            "line": (record or {}).get("line") or None,
            "picture": None,
            "has_words": bool((record or {}).get("words")),
            "step": item["step"],
            "on": None,
            "saved": "2027-01-01",
            "note": None,
            "facts": values,
            "looking": self._looking(found, record),
        }

    def shown(self, list_id: str) -> dict:
        found = self.list_named(list_id)
        return {
            "id": found["id"],
            "path": found["path"],
            "topic": "Lists",
            "name": found["name"],
            "captured": "2027-01-01T20:00:00Z",
            "one": found["one"],
            "many": found["many"],
            "facts": [dict(f) for f in found["facts"]],
            "steps": found["steps"] or TICK_STEPS,
            "view": None,
            "away": found["away"],
            "set_up": bool(found["facts"] or found["steps"]),
            "landed": found["landed"],
            "items": [self._shown_item(found, item) for item in found["items"]],
        }

    def _links_in(self, text: str) -> list[dict]:
        urls = re.findall(r"https?://[^\s()<>\]]+", text)
        out = []
        for url in list(dict.fromkeys(urls))[:WORDS_PER_NOTE]:
            record = self.records.get(url)
            out.append(
                {
                    "url": url,
                    "state": "ok" if record else "new",
                    "title": (record or {}).get("title") or None,
                    "line": (record or {}).get("line") or None,
                    "picture": None,
                    "has_words": bool((record or {}).get("words")),
                    "words": (record or {}).get("words") or None,
                }
            )
        return out

    def _note(self, path: str) -> httpx.Response:
        found = next((one for one in self.lists if one["path"] == path), None)
        if found is not None:
            body = "\n".join(f"- [ ] {item['text']}" for item in found["items"])
            text = f"# {found['name']}\n\n{body}"
        elif path in self.notes:
            text = self.notes[path]
        else:
            return super()._note(path)
        note = {
            "path": path,
            "text": text,
            "version": version_of(text),
            "list": found is not None,
            "off_lists": path in self.off_lists,
            **self.marks.get(path, {}),
            "links": self._links_in(text),
        }
        if found is not None:
            note["list_id"] = found["id"]
        return httpx.Response(200, json=note)

    def respond(self, request: httpx.Request) -> httpx.Response:
        route = (request.method, request.url.path)
        if route in self.refused:
            return httpx.Response(self.refused[route], json={"detail": "refused"})
        body = json.loads(request.content) if request.method == "POST" else {}
        if route == ("GET", "/vault/lists"):
            lists = [self.shown(found["id"]) for found in reversed(self.lists)]
            return httpx.Response(200, json={"lists": lists, "asks": self.asks, "reading": []})
        if route == ("GET", "/vault/links/due"):
            return httpx.Response(200, json={"links": self.due, "total": len(self.due)})
        handlers = {
            "/links/open": self._open,
            "/vault/links": self._put_link,
            "/vault/links/facts": self._put_facts,
            "/vault/lists/put": self._put_on_list,
            "/vault/lists/off": self._take_off,
            "/vault/lists/start": self._start,
            "/vault/lists/stop": self._stop,
            "/vault/lists/keeps": self._keeps,
        }
        if request.method == "POST" and request.url.path in handlers:
            return handlers[request.url.path](body)
        return super().respond(request)

    def _open(self, body: dict) -> httpx.Response:
        found = self.opens.get(body["url"], web_page())
        if isinstance(found, Exception):
            raise found
        if isinstance(found, int):
            return httpx.Response(found, json={"detail": "The page could not be read"})
        return httpx.Response(200, json=found)

    def _put_link(self, body: dict) -> httpx.Response:
        record = self.records.setdefault(body["url"], {"facts": {}})
        for name in ("title", "line", "words"):
            if body["state"] == "ok" and body.get(name) and not record.get(name):
                record[name] = body[name]
        record["state"] = body["state"]
        return httpx.Response(200, json={"state": body["state"], "next": None})

    def _put_facts(self, body: dict) -> httpx.Response:
        url = body["url"]
        if url in self.refused_facts:
            return httpx.Response(500, json={"detail": "refused"})
        if url not in self.records:
            return httpx.Response(403, json={"detail": f"no record for {url}"})
        if len(body["facts"]) > FACTS_PER_PAGE:
            return httpx.Response(422, json={"detail": "at most 12 facts"})
        self.records[url]["facts"].update(body["facts"])
        return httpx.Response(200, json={"facts": len(body["facts"])})

    def _put_on_list(self, body: dict) -> httpx.Response:
        if not 1 <= len(body.get("reason", "")) <= 300:
            return httpx.Response(422, json={"detail": "reason is 1 to 300 characters"})
        found = next((one for one in self.lists if one["id"] == body["list"]), None)
        path = body["path"]
        if found is None or path not in self.notes:
            return httpx.Response(403, json={"detail": "no such list or note"})
        text = self.notes[path]
        if url_of(text) is None:
            return httpx.Response(400, json={"detail": "the note is not one link"})
        item = self._item(text.strip())
        found["items"].append(item)
        found["landed"] = {"item": item["id"], "at": "2027-01-01T20:10:00Z", "reason": "r"}
        archive = f"archive/2027-01/{path}"
        self.archived[(found["id"], item["id"])] = (path, self.notes.pop(path))
        reply = {
            "list": found["id"],
            "path": found["path"],
            "item": item["id"],
            "archive": archive,
            "from": path,
        }
        return httpx.Response(200, json=reply)

    def _take_off(self, body: dict) -> httpx.Response:
        found = next((one for one in self.lists if one["id"] == body["list"]), None)
        if found is None:
            return httpx.Response(403, json={"detail": "no such list"})
        key = (found["id"], body["item"])
        landed = found["landed"] or {}
        if landed.get("item") != body["item"] or key not in self.archived:
            return httpx.Response(409, json={"detail": "the item is not the last landing"})
        path, text = self.archived[key]
        if path in self.notes:
            return httpx.Response(409, json={"detail": f"{path} is taken now"})
        del self.archived[key]
        found["items"] = [item for item in found["items"] if item["id"] != body["item"]]
        found["landed"] = None
        self.notes[path] = text
        self.off_lists.add(path)
        return httpx.Response(200, json={"list": found["id"], "note": path})

    def _start(self, body: dict) -> httpx.Response:
        paths = [body["path"], *body["others"]]
        if any(path not in self.notes for path in paths):
            return httpx.Response(403, json={"detail": "no such note"})
        if not 3 <= len(paths) <= 12 or any(path in self.off_lists for path in paths):
            return httpx.Response(400, json={"detail": "these links cannot start a list"})
        list_id = self.add_list(body["name"], [self.notes[path] for path in paths])
        self.started[list_id] = {path: self.notes.pop(path) for path in paths}
        reply = {"list": list_id, "path": self.list_named(list_id)["path"], "from": body["path"]}
        return httpx.Response(200, json={**reply, "count": len(paths)})

    def _stop(self, body: dict) -> httpx.Response:
        held = self.started.pop(body["list"], None)
        if held is None:
            return httpx.Response(409, json={"detail": "the list was changed since"})
        self.lists = [one for one in self.lists if one["id"] != body["list"]]
        self.notes.update(held)
        self.off_lists.update(held)
        notes = list(held)
        reply = {"list": body["list"], "note": notes[0], "notes": notes}
        return httpx.Response(200, json=reply)

    def _listing(self, folder: str) -> httpx.Response:
        cards = [
            {
                "path": path,
                "folder": path.split("/")[0],
                "time": self.times.get(path, datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")),
                "excerpt": text,
                "version": version_of(text),
                "filed": {"by": "sazed"} if path.startswith("notes/") else None,
                "off_lists": path in self.off_lists,
                **self.marks.get(path, {}),
                "links": self._links_in(text),
            }
            for path, text in sorted(self.notes.items())
        ]
        return httpx.Response(200, json={"notes": cards, "total": len(cards)})

    def _keeps(self, body: dict) -> httpx.Response:
        found = next((one for one in self.lists if one["id"] == body["list"]), None)
        if found is None:
            return httpx.Response(403, json={"detail": "no such list"})
        for name, unset in (("one", "thing"), ("many", "things")):
            if body.get(name) and found[name] == unset:
                found[name] = body[name]
        keys = {fact["key"] for fact in found["facts"]}
        for fact in body.get("facts") or []:
            if fact["key"] not in keys and len(found["facts"]) < 12:
                found["facts"].append(fact)
                keys.add(fact["key"])
        if body.get("steps") and not found["steps"]:
            found["steps"] = body["steps"]
        return httpx.Response(200, json=self.shown(found["id"]))


@dataclass
class Asked:
    name: str
    system: str
    content: str
    schema: dict
    max_tokens: int


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        return _text_of(content.get("text") or content.get("content") or "")
    return "\n".join(_text_of(part) for part in content)


def shaped_by(schema: dict, value):
    """The value in the form the asked schema declares, so a test need not guess its layout."""
    schema = schema.get("schema", schema)
    kinds = schema.get("type") or [o.get("type") for o in schema.get("anyOf", [])]
    kinds = [kinds] if isinstance(kinds, str) else kinds
    if "object" in kinds and isinstance(value, dict) and "properties" in schema:
        return {k: shaped_by(v, value.get(k)) for k, v in schema["properties"].items()}
    if "array" in kinds and isinstance(value, list):
        return [shaped_by(schema["items"], one) for one in value]
    if "string" in kinds:
        if isinstance(value, dict):
            return value.get("name", "")
        if value is None and "null" not in kinds:
            return ""
    if "boolean" in kinds:
        return bool(value)
    return value


def shaped(answer: dict):
    return lambda asked: shaped_by(asked.schema, answer)


class FakeModel:
    """Stands in for app.lists.model.ask: answers by call name and keeps what it was asked."""

    def __init__(self, answers: dict) -> None:
        self.answers = answers
        self.calls: list[Asked] = []
        self.running = 0
        self.most = 0

    async def ask(self, name, system, content, schema, max_tokens):
        asked = Asked(name, _text_of(system), _text_of(content), schema, max_tokens)
        self.calls.append(asked)
        self.running += 1
        self.most = max(self.most, self.running)
        for _ in range(5):
            await asyncio.sleep(0)
        self.running -= 1
        answer = self.answers.get(name)
        if callable(answer):
            answer = answer(asked)
        if isinstance(answer, Exception):
            raise answer
        assert answer is not None, f"unexpected model call {name}"
        return answer, MODEL_USAGE

    def named(self, name: str) -> list[Asked]:
        return [asked for asked in self.calls if asked.name == name]


def install_model(monkeypatch, **answers) -> FakeModel:
    """Replace the list pieces' one model call."""
    from app.lists import model as list_model

    fake = FakeModel(answers)
    monkeypatch.setattr(list_model, "ask", fake.ask)
    return fake
