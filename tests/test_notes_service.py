import logging
from types import SimpleNamespace

import anthropic
import httpx
import pytest

from app.config import settings
from app.lists.model import is_down
from app.notes import filer, service
from app.notes.client import NotesError
from app.notes.filer import file_text, tag_topic
from app.notes.filing import FilerError, FilerUsage, Filing

TOPICS = {"Homelab": 4, "Recipes": 2}


def model_filing(topic="Homelab"):
    return Filing(
        topic=topic, new_topic=False, kind="idea", reason="Names the server.", by_tag=False
    )


def tag_filing():
    return Filing(
        topic="Homelab",
        new_topic=False,
        kind=None,
        reason="Because you typed #homelab.",
        by_tag=True,
    )


def api_error():
    request = httpx.Request("POST", "http://anthropic")
    return anthropic.APIConnectionError(request=request)


@pytest.fixture
def notes(monkeypatch):
    """Notes keyed by path, in the order the listing returns them (newest first)."""
    state = {
        "texts": {},
        "versions": {},
        "calls": [],
        "limit": None,
        "file_errors": {},
        "model_error": None,
    }
    monkeypatch.setattr(service, "_images_unread", {})

    async def fake_list(folder=None, topic="", query="", limit=50, offset=0):
        state["calls"].append(("list", folder))
        state["limit"] = limit
        return {"notes": [{"path": p} for p in state["texts"]], "total": len(state["texts"])}

    async def fake_read(path):
        state["calls"].append(("read", path))
        return {
            "path": path,
            "text": state["texts"][path],
            "version": state["versions"].get(path, "v1"),
        }

    async def fake_topics():
        state["calls"].append(("topics",))
        return dict(TOPICS), 1

    async def fake_projects():
        return ["Finance"]

    async def fake_file_text(text, names, projects=(), **kwargs):
        state["calls"].append(("file_text", text))
        state["projects"] = projects
        if tag_topic(text, names):
            return tag_filing(), None
        if state["model_error"]:
            raise state["model_error"]
        return model_filing(), FilerUsage(100, 20, 0.001)

    async def fake_file_under(path, filing):
        state["calls"].append(("file_under", path))
        if path in state["file_errors"]:
            raise state["file_errors"][path]
        return {
            "path": f"{filing.topic}/{path.split('/')[-1]}",
            "topic": filing.topic,
            "from": path,
        }

    monkeypatch.setattr(service, "list_notes", fake_list)
    monkeypatch.setattr(service, "read_note", fake_read)
    monkeypatch.setattr(service, "topics", fake_topics)
    monkeypatch.setattr(service, "file_text", fake_file_text)
    monkeypatch.setattr(service, "file_under", fake_file_under)
    monkeypatch.setattr(service, "project_topics", fake_projects)
    return state


async def test_file_note_with_the_model(notes):
    notes["texts"]["inbox/a.md"] = "set up the nas"

    result = await service.file_note("inbox/a.md")

    assert [c[0] for c in notes["calls"]] == ["read", "topics", "file_text", "file_under"]
    assert result == {
        "path": "Homelab/a.md",
        "from": "inbox/a.md",
        "topic": "Homelab",
        "new_topic": False,
        "kind": "idea",
        "reason": "Names the server.",
        "by_tag": False,
        "filer": "6",
        "usage": {"input_tokens": 100, "output_tokens": 20, "cost_usd": 0.001},
        "list": None,
    }
    assert notes["projects"] == ["Finance"]


async def test_file_note_by_tag(notes):
    notes["texts"]["inbox/a.md"] = "fix the router #homelab"

    result = await service.file_note("inbox/a.md", allow_model=False)

    assert result["by_tag"] is True
    assert result["usage"] is None
    assert result["kind"] is None
    assert result["from"] == "inbox/a.md"


async def test_file_note_outside_the_inbox(notes):
    with pytest.raises(ValueError, match="only an inbox note can be filed"):
        await service.file_note("Homelab/a.md")

    assert notes["calls"] == []


async def test_file_note_without_the_model_and_without_a_tag(notes):
    notes["texts"]["inbox/a.md"] = "no tag here"

    with pytest.raises(service.ModelNeeded):
        await service.file_note("inbox/a.md", allow_model=False)

    assert [c[0] for c in notes["calls"]] == ["read", "topics"]


async def test_sweep_files_oldest_first(notes):
    for name in ("new", "mid", "old"):
        notes["texts"][f"inbox/{name}.md"] = name

    result = await service.sweep_once()

    assert [f["from"] for f in result["filed"]] == ["inbox/old.md", "inbox/mid.md", "inbox/new.md"]
    assert result["filed"][0] == {
        "path": "Homelab/old.md",
        "from": "inbox/old.md",
        "topic": "Homelab",
        "by_tag": False,
    }
    assert (result["seen"], result["waiting"], result["failed"], result["model_down"]) == (
        3,
        0,
        0,
        False,
    )


async def test_sweep_passes_the_batch_limit(notes, monkeypatch):
    monkeypatch.setattr(settings, "notes_sweep_batch", 7)

    await service.sweep_once()
    assert notes["limit"] == 7
    assert notes["calls"][0] == ("list", "inbox")

    await service.sweep_once(limit=3)
    assert notes["limit"] == 3


async def test_sweep_with_the_model_down_still_files_tagged_notes(notes):
    notes["model_error"] = api_error()
    notes["texts"]["inbox/c.md"] = "late tagged #recipes"
    notes["texts"]["inbox/b.md"] = "untagged two"
    notes["texts"]["inbox/a.md"] = "untagged one"

    result = await service.sweep_once()

    assert [f["from"] for f in result["filed"]] == ["inbox/c.md"]
    assert result["filed"][0]["by_tag"] is True
    assert (result["waiting"], result["failed"], result["model_down"]) == (2, 0, True)
    model_calls = [c for c in notes["calls"] if c[0] == "file_text"]
    assert [c[1] for c in model_calls] == ["untagged one", "late tagged #recipes"]


def status_error(status: int) -> anthropic.APIStatusError:
    request = httpx.Request("POST", "http://anthropic")
    response = httpx.Response(status, request=request)
    errors = {
        400: anthropic.BadRequestError,
        429: anthropic.RateLimitError,
        500: anthropic.InternalServerError,
    }
    return errors.get(status, anthropic.APIStatusError)("boom", response=response, body=None)


@pytest.mark.parametrize(
    ("error", "down"),
    [
        (api_error(), True),
        (status_error(429), True),
        (status_error(500), True),
        (status_error(529), True),
        (status_error(400), False),
        (status_error(413), False),
    ],
)
def test_only_connection_errors_429_and_5xx_mean_the_model_is_down(error, down):
    assert is_down(error) is down


async def test_a_rejected_note_does_not_stall_the_sweep(notes, monkeypatch):
    rejected = status_error(400)

    async def fake_file_text(text, names, projects=(), **kwargs):
        if text == "bad picture":
            raise rejected
        return model_filing(), FilerUsage(100, 20, 0.001)

    monkeypatch.setattr(service, "file_text", fake_file_text)
    notes["texts"]["inbox/b.md"] = "fine"
    notes["texts"]["inbox/a.md"] = "bad picture"

    result = await service.sweep_once()

    assert [f["from"] for f in result["filed"]] == ["inbox/b.md"]
    assert (result["failed"], result["waiting"], result["model_down"]) == (1, 0, False)


async def test_sweep_goes_on_after_a_failed_note(notes):
    notes["texts"]["inbox/c.md"] = "three"
    notes["texts"]["inbox/b.md"] = "two"
    notes["texts"]["inbox/a.md"] = "one"
    notes["file_errors"]["inbox/a.md"] = NotesError(409, "changed")
    notes["file_errors"]["inbox/b.md"] = FilerError("topic is missing or malformed")

    result = await service.sweep_once()

    assert [f["from"] for f in result["filed"]] == ["inbox/c.md"]
    assert (result["failed"], result["waiting"], result["model_down"]) == (2, 0, False)


async def test_sweep_counts_a_held_filing_as_waiting_and_goes_on(notes, caplog):
    """FilingHeld(approval_id) from one note is waiting: not failed, no warning, the rest filed."""
    notes["texts"]["inbox/b.md"] = "two"
    notes["texts"]["inbox/a.md"] = "one"
    notes["file_errors"]["inbox/a.md"] = service.FilingHeld("approval-1")

    result = await service.sweep_once()

    assert [f["from"] for f in result["filed"]] == ["inbox/b.md"]
    assert (result["waiting"], result["failed"]) == (1, 0)
    assert service.FilingHeld("approval-1").approval_id == "approval-1"
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_sweep_does_not_catch_a_failed_listing(monkeypatch):
    async def fake_list(**kwargs):
        raise NotesError(503, "down")

    monkeypatch.setattr(service, "list_notes", fake_list)

    with pytest.raises(NotesError):
        await service.sweep_once()


async def test_sweep_leaves_an_image_only_note_waiting_when_its_image_cannot_be_read(
    notes, monkeypatch
):
    async def missing(path):
        raise NotesError(404, f"no image at {path}")

    monkeypatch.setattr(service, "file_text", file_text)
    monkeypatch.setattr(filer, "read_image", missing)
    notes["texts"]["inbox/a.md"] = "![](/attachments/2026-12/abc12345-1.webp)"

    result = await service.sweep_once()

    assert result["filed"] == []
    assert (result["waiting"], result["failed"], result["model_down"]) == (1, 0, False)
    assert ("file_under", "inbox/a.md") not in notes["calls"]


PICTURE = "![](/attachments/2026-12/abc12345-1.webp)"
ANSWER = '{"topic": "Homelab", "kind": "idea", "reason": "Because it names it.", "image_text": ""}'


@pytest.fixture
def model(notes, monkeypatch):
    """The real filer against a scripted model; each reply is answer text, "cut" or an error."""
    seen = {"calls": [], "replies": [], "images_read": 0}

    async def read_image(path):
        seen["images_read"] += 1
        return b"RIFFxxxxWEBP", "image/webp"

    async def create(**kwargs):
        seen["calls"].append(isinstance(kwargs["messages"][0]["content"], list))
        reply = seen["replies"].pop(0)
        if isinstance(reply, Exception):
            raise reply
        stop = "max_tokens" if reply == "cut" else "end_turn"
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=reply)],
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
            stop_reason=stop,
        )

    client = SimpleNamespace(messages=SimpleNamespace(create=create))
    monkeypatch.setattr(settings, "llm_cost_tracking", False)
    monkeypatch.setattr(service, "file_text", file_text)
    monkeypatch.setattr(filer, "read_image", read_image)
    monkeypatch.setattr(filer, "get_client", lambda: client)
    return seen


async def test_an_image_only_note_the_model_cannot_read_is_never_sent_again(notes, model):
    """The second sweep makes no model call and reads no image for that version."""
    notes["texts"]["inbox/a.md"] = PICTURE
    model["replies"] = ["cut", "cut"]

    first = await service.sweep_once()
    second = await service.sweep_once()

    assert model["calls"] == [True, True]
    assert model["images_read"] == 1
    assert (first["waiting"], second["waiting"]) == (1, 1)


async def test_a_new_version_reads_the_images_again(notes, model):
    notes["texts"]["inbox/a.md"] = PICTURE
    model["replies"] = ["cut", "cut", ANSWER]

    await service.sweep_once()
    notes["versions"]["inbox/a.md"] = "v2"
    result = await service.sweep_once()

    assert model["calls"] == [True, True, True]
    assert [f["from"] for f in result["filed"]] == ["inbox/a.md"]


async def test_a_note_whose_images_failed_is_filed_on_its_text_next_sweep(notes, model):
    """Images failed, then the text call failed: the next sweep tries the text once, no image."""
    notes["texts"]["inbox/a.md"] = f"{PICTURE}\nmilk"
    model["replies"] = ["cut", "cut", "not json", ANSWER]

    first = await service.sweep_once()
    second = await service.sweep_once()

    assert model["calls"] == [True, True, False, False]
    assert model["images_read"] == 1
    assert first["failed"] == 1
    assert [f["from"] for f in second["filed"]] == ["inbox/a.md"]
    assert service._images_unread == {}


async def test_a_text_call_that_keeps_failing_is_tried_once_more_per_version(notes, model):
    notes["texts"]["inbox/a.md"] = f"{PICTURE}\nmilk"
    model["replies"] = ["cut", "cut", "not json", "not json"]

    results = [await service.sweep_once() for _ in range(3)]

    assert model["calls"] == [True, True, False, False]
    assert [(r["failed"], r["waiting"]) for r in results] == [(1, 0), (1, 0), (0, 1)]
