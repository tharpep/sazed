"""Card 08add740: the notes filer files through execute_tool, so the check and the record see it."""

import logging
import re
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

import app
from app.abilities import classification
from app.agent import tools
from app.agent.context import ToolContext
from app.config import settings
from app.notes import service
from app.notes.client import NotesError
from app.notes.filing import FilerUsage
from app.policy import snapshot
from app.record import store as record_store
from app.routers import notes as notes_router
from tests import notes_vault
from tests.notes_vault import FILING

APP_DIR = Path(app.__file__).parent
FILING_TOOL = "vault_file_note"
POSTS_TO_FILE_ROUTE = re.compile(r"/vault/file|[\"']post[\"']\s*,\s*[\"']/file[\"']")


CHAT = ToolContext(actor="chat", session_id="s-1", run_id=None, interactive=True)
THINK = ToolContext(actor="think", session_id="s-1", run_id="run-1", interactive=False)
OTHER_AUTOMATIONS = [
    ToolContext(actor="automation", session_id=None, run_id="run-1", interactive=False),
    ToolContext(actor="automation", session_id="s-1", run_id=None, interactive=False),
    ToolContext(actor="automation", session_id=None, run_id=None, interactive=True),
    ToolContext(actor="automation", session_id=None, run_id=None, interactive=False),
]


@pytest.fixture
def vault(monkeypatch):
    return notes_vault.install(monkeypatch)


@pytest.fixture
def strict(monkeypatch):
    monkeypatch.setattr(settings, "autonomy_line_strict", True)


@pytest.fixture
def inbox(monkeypatch):
    """The sweep sees one inbox note, and every model call it makes is counted."""
    model_calls: list[str] = []

    async def listing(folder=None, topic="", query="", limit=50, offset=0):
        return {"notes": [{"path": notes_vault.SOURCE}], "total": 1}

    async def file_text(text, names, projects=(), **kwargs):
        model_calls.append(text)
        return FILING, FilerUsage(100, 20, 0.001)

    monkeypatch.setattr(service, "list_notes", listing)
    monkeypatch.setattr(service, "file_text", file_text)
    return model_calls


def test_the_filing_tool_is_a_classified_gateway_tool_for_the_file_route():
    """vault_file_note is defined once, POSTs /vault/file, and has a class in an ability file."""
    [defined] = [t for t in tools.TOOLS if t.name == FILING_TOOL]
    assert (defined.method, defined.endpoint) == ("POST", "/vault/file")
    assert classification(FILING_TOOL) is not None


async def test_filing_a_note_runs_the_filing_tool_through_the_check(vault, recorded_rows):
    """service.file_note leaves one done vault_file_note row and sends the gateway its one POST."""
    result = await service.file_note(notes_vault.SOURCE)

    assert result["path"] == notes_vault.STORED["path"]
    assert [(r["tool"], r["status"]) for r in recorded_rows] == [(FILING_TOOL, "done")]
    assert vault.posted_bodies() == [notes_vault.FILE_BODY]


def test_only_the_tool_definition_posts_to_the_vault_file_route():
    """No file in app/ names the /vault/file route except the one that defines the tool."""
    found = {
        path.relative_to(APP_DIR).as_posix()
        for path in APP_DIR.rglob("*.py")
        if POSTS_TO_FILE_ROUTE.search(path.read_text(encoding="utf-8"))
    }
    assert found == {"agent/tools.py"}


@pytest.mark.parametrize(
    ("filing", "field", "sent"),
    [
        (replace(FILING, image_text="MILK 2.49"), "image_text", "MILK 2.49"),
        (replace(FILING, kind=None), "kind", ""),
    ],
)
async def test_the_filing_body_carries_image_text_and_sends_absent_kind_as_empty(
    monkeypatch, filing, field, sent
):
    """The filing tool's body keeps the image text and turns an absent kind into ""."""
    run = AsyncMock(return_value=SimpleNamespace(status="success", content="{}"))
    monkeypatch.setattr(service, "execute_tool", run)
    await service.file_under("a.md", filing)
    assert run.await_args.args[1][field] == sent


async def test_a_held_filing_raises_filing_held_with_the_approval_id(vault, strict, memory_record):
    """Strict on: file_under raises FilingHeld(approval_id) and posts nothing."""
    assert not issubclass(service.FilingHeld, NotesError)

    with pytest.raises(service.FilingHeld) as held:
        await service.file_under(notes_vault.SOURCE, FILING)

    assert memory_record.holds == [held.value.approval_id]
    assert vault.posts() == []


async def test_file_note_lets_a_held_filing_through_as_filing_held(vault, strict, memory_record):
    """The model has chosen a topic and the filing is held: file_note raises FilingHeld too."""
    with pytest.raises(service.FilingHeld) as held:
        await service.file_note(notes_vault.SOURCE)

    assert memory_record.holds == [held.value.approval_id]


async def test_a_held_filing_answers_202_with_the_approval_id(vault, strict, memory_record):
    """POST /file on a held filing is accepted, not an error, and names the approval."""
    api = FastAPI()
    api.include_router(notes_router.router)
    transport = httpx.ASGITransport(app=api)
    async with httpx.AsyncClient(transport=transport, base_url="http://api.test") as client:
        resp = await client.post("/file", json={"path": notes_vault.SOURCE})

    assert resp.status_code == 202
    assert resp.json()["approval_id"] == memory_record.holds[0]


async def test_the_sweep_counts_a_held_filing_as_waiting_and_warns_of_nothing(
    vault, strict, inbox, memory_record, caplog
):
    """A held filing is waiting for Pryce: not failed, and no warning is logged."""
    caplog.set_level(logging.DEBUG)

    result = await service.sweep_once()

    assert (result["seen"], result["filed"], result["waiting"], result["failed"]) == (1, [], 1, 0)
    assert len(memory_record.holds) == 1
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_the_sweep_does_not_ask_the_model_again_for_a_note_already_held(
    vault, strict, inbox, memory_record
):
    """The second sweep skips the held note before any model call and adds no approval."""
    first = await service.sweep_once()
    second = await service.sweep_once()

    assert inbox == ["set up the nas"]
    assert (first["waiting"], second["waiting"]) == (1, 1)
    assert (second["filed"], second["failed"]) == ([], 0)
    assert len(memory_record.approvals) == 1
    assert vault.posts() == []


async def test_the_sweep_skips_a_note_whose_filing_was_held_before_it_started(
    vault, inbox, memory_record
):
    """A filing already held for the note's path is skipped by the sweep."""
    memory_record.seed_held(
        service.FILING_TOOL,
        {**notes_vault.FILE_BODY, "topic": "Recipes"},
        status="pending",
        actor="automation",
    )

    result = await service.sweep_once()

    assert inbox == []
    assert (result["filed"], result["waiting"], result["failed"]) == ([], 1, 0)
    assert vault.posts() == []


async def test_a_second_filing_of_a_held_path_adds_no_second_approval(
    vault, strict, memory_record, recorded_rows
):
    """Held twice for one path under two topics: one approval, one held row, the same id."""
    with pytest.raises(service.FilingHeld) as first:
        await service.file_under(notes_vault.SOURCE, FILING)
    with pytest.raises(service.FilingHeld) as second:
        await service.file_under(notes_vault.SOURCE, replace(FILING, topic="Recipes"))

    assert second.value.approval_id == first.value.approval_id
    assert len(memory_record.approvals) == 1
    assert [r["status"] for r in recorded_rows] == ["held"]


def test_the_notes_filer_is_the_automation_context_the_service_exposes():
    """service.FILER is the one context whose calls vault_file_note accepts."""
    assert (service.FILER.actor, service.FILER.interactive) == ("automation", False)


@pytest.mark.parametrize("strict_on", [False, True])
@pytest.mark.parametrize(
    "ctx",
    [CHAT, replace(CHAT, interactive=False), THINK, *OTHER_AUTOMATIONS],
    ids=[
        "chat",
        "chat-quiet",
        "think",
        "automation-run",
        "automation-session",
        "automation-live",
        "automation-bare",
    ],
)
def test_only_the_filer_may_call_the_filing_tool(monkeypatch, ctx, strict_on):
    """check_call blocks vault_file_note for chat, think and any automation but the filer's."""
    monkeypatch.setattr(settings, "autonomy_line_strict", strict_on)

    decision = tools.check_call(FILING_TOOL, notes_vault.FILE_BODY, ctx)

    assert decision.verdict == "block"


def test_the_filer_still_gets_a_verdict_from_the_class_rules(monkeypatch):
    """The filer's own context, with or without a policy snapshot, is allowed (strict off)."""
    monkeypatch.setattr(settings, "autonomy_line_strict", False)

    plain = tools.check_call(FILING_TOOL, notes_vault.FILE_BODY, service.FILER)
    snapped = tools.check_call(
        FILING_TOOL, notes_vault.FILE_BODY, replace(service.FILER, policy=snapshot())
    )

    assert (plain.verdict, snapped.verdict) == ("allow", "allow")


def test_the_filer_is_paused_by_the_strict_line_not_blocked(monkeypatch):
    """With strict on, the filer's reversible call pauses to be held."""
    monkeypatch.setattr(settings, "autonomy_line_strict", True)

    decision = tools.check_call(FILING_TOOL, notes_vault.FILE_BODY, service.FILER)

    assert decision.verdict == "pause"


def test_the_filing_tool_is_registered_but_not_declared_to_chat():
    """The gateway can still dispatch vault_file_note; the model is never offered it."""
    assert FILING_TOOL in tools._tool_index
    assert FILING_TOOL not in {t["name"] for t in tools.CHAT_TOOLS}


async def test_chat_cannot_run_the_filing_tool_even_when_the_model_names_it(vault, recorded_rows):
    """A chat call is refused, recorded as blocked, and never reaches the gateway."""
    result = await tools.execute_tool(FILING_TOOL, notes_vault.FILE_BODY, CHAT)

    assert result.status == "error"
    assert vault.posts() == []
    assert [(r["decision"], r["status"]) for r in recorded_rows] == [("block", "failed")]


async def test_the_filer_runs_the_filing_tool(vault, recorded_rows):
    """The filer's own call is posted once and recorded done."""
    await service.file_under(notes_vault.SOURCE, FILING)

    assert len(vault.posts()) == 1
    assert [(r["actor"], r["decision"], r["status"]) for r in recorded_rows] == [
        ("automation", "allow", "done")
    ]


@pytest.mark.parametrize(
    "error", [httpx.ReadTimeout("slow"), httpx.ConnectError("down")], ids=["timeout", "request"]
)
async def test_a_transport_error_on_filing_is_a_503(vault, error):
    """A gateway timeout or request error becomes NotesError(503), like every other notes call."""
    vault.file_error = error

    with pytest.raises(NotesError) as raised:
        await service.file_under(notes_vault.SOURCE, FILING)

    assert raised.value.status == 503


async def test_a_timed_out_filing_is_sent_once(vault):
    """vault_file_note is not retried on a timeout: the first request may already have filed."""
    vault.file_error = httpx.ReadTimeout("slow")

    with pytest.raises(NotesError):
        await service.file_under(notes_vault.SOURCE, FILING)

    assert len(vault.posts()) == 1


async def test_a_gateway_refusal_stays_an_error_with_its_status(vault):
    """The gateway's 409 reaches the caller as NotesError(409, its detail)."""
    vault.file_reply = httpx.Response(409, json={"detail": "the note changed"})

    with pytest.raises(NotesError) as raised:
        await service.file_under(notes_vault.SOURCE, FILING)

    assert (raised.value.status, raised.value.detail) == (409, "the note changed")


async def test_an_unavailable_record_stays_an_error_and_sends_nothing(monkeypatch, vault):
    """With no change record the tool does not run, and the caller sees a NotesError."""

    async def down(*args, **kwargs):
        raise RuntimeError("no database")

    monkeypatch.setattr(record_store, "open_row", down)

    with pytest.raises(NotesError):
        await service.file_under(notes_vault.SOURCE, FILING)

    assert vault.posts() == []


@pytest.mark.parametrize("strict_on", [False, True])
async def test_the_filers_call_records_the_level_it_was_decided_at(
    monkeypatch, vault, memory_record, strict_on
):
    """The setting flips between decide and record; the row's level still matches the verdict."""
    monkeypatch.setattr(settings, "autonomy_line_strict", strict_on)
    recorded: list[tuple[str, str]] = []

    def spy(real):
        async def wrapped(ctx, tool, args, c, decision):
            recorded.append((decision.verdict, record_store.level(ctx)))
            return await real(ctx, tool, args, c, decision)

        return wrapped

    monkeypatch.setattr(record_store, "open_row", spy(record_store.open_row))
    monkeypatch.setattr(record_store, "hold", spy(record_store.hold))
    decide = tools.check_call

    def decide_then_flip(name, args, ctx):
        decision = decide(name, args, ctx)
        monkeypatch.setattr(settings, "autonomy_line_strict", not strict_on)
        return decision

    monkeypatch.setattr(tools, "check_call", decide_then_flip)

    with pytest.raises(Exception) if strict_on else nullcontext():
        await service.file_under(notes_vault.SOURCE, FILING)

    expected = ("pause", "strict") if strict_on else ("allow", "standard")
    assert recorded == [expected]
