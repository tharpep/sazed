"""Card 70957fff, slice 3: the undo tool, its recipe, its context and its record column."""

import asyncio
import json
import re
import uuid
from dataclasses import replace
from pathlib import Path
from typing import get_args, get_type_hints
from unittest.mock import AsyncMock

import asyncpg
import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

import app
from app import db
from app.abilities import classification
from app.agent import context, tools
from app.agent.context import FILER, ToolContext
from app.config import settings
from app.notes import service
from app.policy import Decision
from app.policy.decide import ToolCall
from app.record import store
from app.routers import record as record_router
from tests import notes_vault
from tests.notes_vault import FILED_PATH, FILING, ORIGINAL, SOURCE, version_of
from tests.test_change_record import RecordingPool

APP_DIR = Path(app.__file__).parent
MIGRATIONS = APP_DIR / "migrations"
FILING_TOOL = "vault_file_note"
UNDO_TOOL = "vault_unfile_note"
POSTS_TO_UNFILE_ROUTE = re.compile(r"/vault/unfile|[\"']post[\"']\s*,\s*[\"']/unfile[\"']")
ARGS = {"path": FILED_PATH, "version": "f1"}
FILED = {"path": FILED_PATH, "from": SOURCE, "topic": "Homelab", "version": "f1"}
CHAT = ToolContext(actor="chat", session_id="s-1", run_id=None, interactive=True)
THINK = ToolContext(actor="think", session_id="s-1", run_id="run-1", interactive=False)
AUTOMATION = ToolContext(actor="automation", session_id=None, run_id="run-1", interactive=False)


def _console(undo_of: int | None = 1, interactive: bool = True, tainted: bool = False):
    return ToolContext(
        actor="console",
        session_id=None,
        run_id="undo:1",
        interactive=interactive,
        tainted=tainted,
        undo_of=undo_of,
    )


UNLINKED = {
    "chat": lambda: CHAT,
    "chat-quiet": lambda: replace(CHAT, interactive=False),
    "think": lambda: THINK,
    "automation": lambda: AUTOMATION,
    "automation-live": lambda: replace(AUTOMATION, interactive=True),
    "filer": lambda: FILER,
    "console": lambda: _console(undo_of=None),
    "console-quiet": lambda: _console(undo_of=None, interactive=False),
}


@pytest.fixture
def recipes():
    from app.abilities import undo

    return undo


@pytest.fixture
def vault(monkeypatch):
    return notes_vault.install(monkeypatch, notes_vault.StatefulVault())


@pytest.fixture
def strict_later(monkeypatch):
    """A function that turns the strict autonomy line on once a test has filed its note."""
    return lambda: monkeypatch.setattr(settings, "autonomy_line_strict", True)


async def _filed() -> dict:
    return await service.file_under(SOURCE, FILING)


def _unfile_args(filed: dict) -> dict:
    return {"path": filed["path"], "version": filed["version"]}


def test_the_filing_recipe_builds_the_unfile_call_from_the_args_and_the_result(recipes):
    """The inverse of a filing un-files the path the vault returned at the version it returned."""
    inverse = recipes.RECIPES[FILING_TOOL](notes_vault.FILE_BODY, FILED)

    assert inverse == {"tool": UNDO_TOOL, "args": {"path": FILED_PATH, "version": "f1"}}


@pytest.mark.parametrize("missing", ["path", "version"])
def test_the_filing_recipe_gives_no_inverse_when_the_result_lacks_a_key(recipes, missing):
    """A result without the path or without the version has no undo."""
    result = {k: v for k, v in FILED.items() if k != missing}

    assert recipes.RECIPES[FILING_TOOL](notes_vault.FILE_BODY, result) is None


def test_the_unfile_tool_posts_to_the_unfile_route_and_is_offered_to_no_one():
    """vault_unfile_note is one registered POST /vault/unfile tool in no tool list or category."""
    [defined] = [t for t in tools.TOOLS if t.name == UNDO_TOOL]

    assert (defined.method, defined.endpoint) == ("POST", "/vault/unfile")
    assert set(defined.input_schema["required"]) == {"path", "version"}
    assert UNDO_TOOL in tools._tool_index
    assert UNDO_TOOL not in {t["name"] for t in tools.CHAT_TOOLS}
    assert UNDO_TOOL not in {t["name"] for t in tools.get_think_tool_schemas()}
    assert all(UNDO_TOOL not in names for names in tools.ACTOR_TOOLS.values())
    assert all(UNDO_TOOL not in members for members in tools.TOOL_CATEGORIES.values())


def test_the_unfile_tool_is_sent_once_and_undo_only():
    """A timed-out un-file is never retried, and the context module names it undo-only."""
    assert UNDO_TOOL in tools.SENT_ONCE_TOOLS
    assert FILING_TOOL in tools.SENT_ONCE_TOOLS
    assert UNDO_TOOL in context.UNDO_ONLY_TOOLS
    assert UNDO_TOOL not in context.FILER_ONLY_TOOLS


def test_only_the_tool_definition_posts_to_the_vault_unfile_route():
    """No file in app/ names the /vault/unfile route except the one that defines the tool."""
    found = {
        path.relative_to(APP_DIR).as_posix()
        for path in APP_DIR.rglob("*.py")
        if POSTS_TO_UNFILE_ROUTE.search(path.read_text(encoding="utf-8"))
    }

    assert found == {"agent/tools.py"}


@pytest.mark.parametrize("strict_on", [False, True])
@pytest.mark.parametrize("ctx", UNLINKED)
def test_the_unfile_tool_is_blocked_for_every_actor_without_undo_of(monkeypatch, ctx, strict_on):
    """check_call blocks vault_unfile_note unless the context is an undo of a record row."""
    monkeypatch.setattr(settings, "autonomy_line_strict", strict_on)

    assert tools.check_call(UNDO_TOOL, ARGS, UNLINKED[ctx]()).verdict == "block"


@pytest.mark.parametrize(("strict_on", "verdict"), [(False, "allow"), (True, "pause")])
def test_an_undo_gets_the_verdict_its_class_gives(monkeypatch, strict_on, verdict):
    """A console undo of a row is a reversible call: allowed, or paused with strict on."""
    monkeypatch.setattr(settings, "autonomy_line_strict", strict_on)

    assert tools.check_call(UNDO_TOOL, ARGS, _console()).verdict == verdict


@pytest.mark.parametrize("strict_on", [False, True])
@pytest.mark.parametrize("tainted", [False, True])
@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("create_task", {"list_id": "l-1", "title": "a"}),
        ("send_email", {"to": "a@example.com", "subject": "hi", "body": "hi"}),
        ("memory_update", {"content": "x"}),
        ("get_tasks", {"list_id": "l-1"}),
        ("vault_file_note", notes_vault.FILE_BODY),
        (UNDO_TOOL, ARGS),
    ],
)
def test_console_is_decided_like_any_other_actor(monkeypatch, tool, args, tainted, strict_on):
    """The console label exempts nothing: its verdict equals an automation's for the same call."""
    monkeypatch.setattr(settings, "autonomy_line_strict", strict_on)
    console = _console(tainted=tainted)

    assert tools.check_call(tool, args, console).verdict == (
        tools.check_call(tool, args, replace(console, actor="automation")).verdict
    )
    assert "console" not in tools.ACTOR_TOOLS


def test_console_joins_the_actor_literal_of_the_context_and_the_policy_call():
    """ToolContext.actor and ToolCall.actor both allow console, and undo_of defaults to None."""
    assert "console" in get_args(get_type_hints(ToolContext)["actor"])
    assert "console" in get_args(get_type_hints(ToolCall)["actor"])
    assert CHAT.undo_of is None


def test_a_held_payload_carries_undo_of():
    """The payload that a release rebuilds the context from names the row being undone."""
    decision = Decision("pause", "x")

    assert store.held_payload(_console(), UNDO_TOOL, ARGS, decision)["undo_of"] == 1
    assert store.held_payload(_console(undo_of=None), UNDO_TOOL, ARGS, decision)["undo_of"] is None


@pytest.mark.real_record
async def test_open_row_writes_the_row_it_undoes(monkeypatch):
    """The real open_row puts the context's undo_of into the INSERT's columns and values."""
    pool = RecordingPool()
    monkeypatch.setattr(db, "_pool", pool)

    await store.open_row(
        _console(undo_of=4242),
        UNDO_TOOL,
        ARGS,
        classification(UNDO_TOOL),
        Decision("allow"),
    )

    sql, params = pool.calls[0]
    assert "undo_of" in sql.split("VALUES")[0]
    assert 4242 in params


async def test_an_undo_through_execute_tool_puts_the_note_back(vault, recorded_rows):
    """The console's undo of a filing posts /vault/unfile once and records a done row."""
    filed = await _filed()

    result = await tools.execute_tool(UNDO_TOOL, _unfile_args(filed), _console())

    assert result.status == "success"
    assert json.loads(result.content) == {
        "path": SOURCE,
        "from": FILED_PATH,
        "version": notes_vault.version_of(ORIGINAL),
    }
    assert vault.notes == {SOURCE: ORIGINAL}
    assert len(vault.unfile_posts()) == 1
    assert [(r["actor"], r["tool"], r["decision"], r["status"]) for r in recorded_rows] == [
        ("automation", FILING_TOOL, "allow", "done"),
        ("console", UNDO_TOOL, "allow", "done"),
    ]
    assert recorded_rows[1]["cls"] == "reversible"


async def test_a_timed_out_unfile_is_sent_once_and_recorded_failed(vault, recorded_rows):
    """A timeout is not retried, since the first request may already have un-filed the note."""
    vault.unfile_error = httpx.ReadTimeout("slow")

    result = await tools.execute_tool(UNDO_TOOL, ARGS, _console())

    assert result.status == "error"
    assert len(vault.unfile_posts()) == 1
    assert [r["status"] for r in recorded_rows] == ["failed"]


@pytest.mark.parametrize("ctx", ["chat", "filer", "console"])
async def test_execute_tool_refuses_the_unfile_tool_without_undo_of(vault, recorded_rows, ctx):
    """Naming the tool is not enough: the call is recorded blocked and never reaches the vault."""
    result = await tools.execute_tool(UNDO_TOOL, ARGS, UNLINKED[ctx]())

    assert result.status == "error"
    assert vault.unfile_posts() == []
    assert [(r["decision"], r["status"]) for r in recorded_rows] == [("block", "failed")]


async def test_a_held_undo_runs_once_on_approve_because_release_carries_undo_of(
    vault, memory_record, strict_later
):
    """With the strict line on, a held undo runs on approve: release carries undo_of."""
    from app.agent import holds

    filed = await _filed()
    strict_later()

    held = await tools.execute_tool(UNDO_TOOL, _unfile_args(filed), _console())

    assert (held.status, held.ran) == ("held", False)
    assert vault.unfile_posts() == []
    [approval_id] = memory_record.holds
    approval = memory_record.approvals[approval_id]
    assert (approval["payload"]["actor"], approval["payload"]["undo_of"]) == ("console", 1)

    approval["status"] = "approved"
    result = await holds.release({"id": uuid.UUID(approval_id), "payload": approval["payload"]})

    assert result.status == "success"
    assert len(vault.unfile_posts()) == 1
    assert vault.notes == {SOURCE: ORIGINAL}
    assert [r["status"] for r in memory_record.rows] == ["done", "released", "done"]


async def test_a_held_undo_pushes_that_an_undo_is_waiting_and_leaks_nothing_of_the_call(
    vault, held_pushes, strict_later
):
    """The push for a held undo says it is an undo waiting, without the note's path."""
    strict_later()

    await tools.execute_tool(UNDO_TOOL, ARGS, _console())
    await asyncio.sleep(0)

    held_pushes.assert_awaited_once()
    kind, title, body = held_pushes.await_args.args
    sent = f"{title} {body}"
    assert kind == "permission"
    assert "undo" in sent.lower()
    assert "waiting" in body.lower()
    assert FILED_PATH not in sent


@pytest.fixture
def sql_056() -> str:
    [path] = MIGRATIONS.glob("056_*.sql")
    return " ".join(re.sub(r"--[^\n]*", "", path.read_text(encoding="utf-8")).lower().split())


def test_migration_056_adds_a_nullable_jsonb_undo_column_it_can_add_twice(sql_056):
    """change_record.undo is JSONB, nullable, added IF NOT EXISTS."""
    added = re.search(
        r"alter table change_record add column if not exists undo jsonb\b([^;,]*)", sql_056
    )

    assert added is not None
    assert "not null" not in added.group(1)


def test_migration_056_allows_one_live_undo_per_row_and_can_run_twice(sql_056):
    """A partial unique index on undo_of for checked and done rows, created IF NOT EXISTS."""
    assert re.search(
        r"create unique index if not exists \w+ on change_record ?\( ?undo_of ?\)"
        r" where status in ?\( ?'checked' ?, ?'done' ?\)",
        sql_056,
    )
    assert "drop " not in sql_056


def test_migration_056_adds_a_nullable_target_version_column_it_can_add_twice(sql_056):
    """change_record.target_version is TEXT, nullable, added IF NOT EXISTS beside undo."""
    added = re.search(
        r"alter table change_record add column if not exists target_version text\b([^;,]*)",
        sql_056,
    )

    assert added is not None
    assert "not null" not in added.group(1)
    assert sql_056.count("add column") == sql_056.count("add column if not exists") == 2


UNFILED_PATH = "inbox/" + "é" * 60 + ".md"
UNFILED_FROM = "Homelab/" + "é" * 60 + ".md"
UNFILED_LONG = json.dumps({"path": UNFILED_PATH, "from": UNFILED_FROM, "version": "r1"})
UNFILED_SHORT = json.dumps({"path": SOURCE, "from": FILED_PATH, "version": "r2"})


class ClosingPool:
    """A pool stand-in for close_row: the row it returns, and every query with its parameters."""

    def __init__(self, tool: str, args: dict) -> None:
        self.row = {"tool": tool, "args": json.dumps(args)}
        self.calls: list[tuple[str, tuple]] = []

    async def fetchrow(self, sql, *params):
        self.calls.append((" ".join(sql.split()), params))
        return self.row

    async def execute(self, sql, *params):
        self.calls.append((" ".join(sql.split()), params))
        return "UPDATE 1"

    async def fetchval(self, sql, *params):
        self.calls.append((" ".join(sql.split()), params))
        return 1

    def written(self) -> list:
        return [value for _, params in self.calls for value in params]


@pytest.mark.real_record
@pytest.mark.parametrize("content", [UNFILED_LONG, UNFILED_SHORT], ids=["over-300", "short"])
async def test_closing_a_done_unfile_row_writes_target_version_and_effect_from_the_full_result(
    monkeypatch, content
):
    """The restored path and version come from the whole result, not from the 300-char summary."""
    assert (len(UNFILED_LONG) > store.SUMMARY_CHARS) and (len(UNFILED_SHORT) < store.SUMMARY_CHARS)
    pool = ClosingPool(UNDO_TOOL, ARGS)
    monkeypatch.setattr(db, "_pool", pool)
    restored = json.loads(content)

    await store.close_row(9, "done", content)

    written = pool.written()
    assert restored["path"] in written
    assert restored["version"] in written
    assert f"unfiled note {restored['path']}" in written
    assert any("target_version" in sql for sql, _ in pool.calls)
    assert content[: store.SUMMARY_CHARS] in written


@pytest.mark.real_record
@pytest.mark.parametrize(
    ("status", "content"),
    [("failed", "Error 409: x changed since it was filed"), ("done", "not json at all")],
    ids=["failed", "not-json"],
)
async def test_closing_an_unfile_row_that_failed_or_has_no_result_writes_no_target(
    monkeypatch, status, content
):
    """Only a done un-file row with a readable result names the note it put back."""
    pool = ClosingPool(UNDO_TOOL, ARGS)
    monkeypatch.setattr(db, "_pool", pool)

    await store.close_row(9, status, content)

    assert not any(str(v).startswith("unfiled note") for v in pool.written())
    assert not any("target_version" in sql and "UPDATE" in sql and v for sql, v in pool.calls[1:])


@pytest.mark.real_record
async def test_closing_a_filing_row_writes_no_target_version(monkeypatch):
    """A filing's target is the filed path; target_version stays with the un-file row."""
    filed = json.dumps(FILED)
    pool = ClosingPool(FILING_TOOL, notes_vault.FILE_BODY)
    monkeypatch.setattr(db, "_pool", pool)

    await store.close_row(9, "done", filed)

    assert FILED_PATH in pool.written()
    assert not any(str(v).startswith("unfiled note") for v in pool.written())


async def _lost_the_race(*args, **kwargs):
    raise asyncpg.UniqueViolationError(
        'duplicate key value violates unique constraint "change_record_one_live_undo_idx"'
    )


async def _store_is_down(*args, **kwargs):
    raise RuntimeError("db down")


async def test_a_second_live_undo_is_its_own_not_run_result(vault, memory_record, monkeypatch):
    """Losing the unique index on undo_of answers 'already undone', and runs and records nothing."""
    monkeypatch.setattr(store, "open_row", _lost_the_race)

    result = await tools.execute_tool(UNDO_TOOL, ARGS, _console())

    assert (result.status, result.ran) == ("error", False)
    assert result.error.startswith("already undone")
    assert vault.unfile_posts() == []
    assert memory_record.rows == []


async def test_any_other_failure_to_open_the_row_is_still_the_record_unavailable(
    vault, memory_record, monkeypatch
):
    """Only the unique violation on undo_of gets the new answer."""
    monkeypatch.setattr(store, "open_row", _store_is_down)

    result = await tools.execute_tool(UNDO_TOOL, ARGS, _console())

    assert (result.status, result.ran) == ("error", False)
    assert result.error.startswith("The change record is unavailable")
    assert vault.unfile_posts() == []


@pytest.fixture
def release_of_a_held_undo(vault, memory_record, strict_later, monkeypatch):
    """A held, approved undo of a filed note, with the two recovery steps counted."""
    from app.agent import holds

    async def prepare():
        filed = await _filed()
        strict_later()
        held = await tools.execute_tool(UNDO_TOOL, _unfile_args(filed), _console())
        assert held.status == "held"
        [approval_id] = memory_record.holds
        approval = memory_record.approvals[approval_id]
        approval["status"] = "approved"
        reopen, reopen_held = AsyncMock(return_value=True), AsyncMock(return_value=True)
        monkeypatch.setattr(holds.approvals, "reopen", reopen)
        monkeypatch.setattr(store, "reopen_held", reopen_held)
        row = {"id": uuid.UUID(approval_id), "payload": approval["payload"]}
        return approval_id, row, reopen, reopen_held

    return prepare


async def test_a_release_that_lost_the_undo_race_settles_the_approval_and_does_not_recover_it(
    vault, memory_record, monkeypatch, release_of_a_held_undo
):
    """The approval leaves the queue as released, and nothing puts it back to pending."""
    from app.agent import holds

    approval_id, row, reopen, reopen_held = await release_of_a_held_undo()
    monkeypatch.setattr(store, "open_row", _lost_the_race)

    result = await holds.release(row)

    assert result is not None
    assert (result.status, result.ran) == ("error", False)
    assert result.error.startswith("already undone")
    reopen.assert_not_awaited()
    reopen_held.assert_not_awaited()
    assert memory_record.settled == [(approval_id, "released")]
    assert [r["status"] for r in memory_record.rows] == ["done", "released"]
    assert memory_record.approvals[approval_id]["consumed"] is True
    assert len(vault.unfile_posts()) == 0


async def test_a_release_that_could_not_open_its_row_still_goes_back_to_pending(
    vault, memory_record, monkeypatch, release_of_a_held_undo
):
    """Recovery stays for every other not-run result: the control for the race case above."""
    from app.agent import holds

    _, row, reopen, reopen_held = await release_of_a_held_undo()
    monkeypatch.setattr(store, "open_row", _store_is_down)

    result = await holds.release(row)

    assert result is not None
    assert result.ran is False
    reopen.assert_awaited_once()
    reopen_held.assert_awaited_once()


@pytest_asyncio.fixture
async def api(monkeypatch):
    monkeypatch.setattr(settings, "api_key", "")
    monkeypatch.setattr(settings, "autonomy_line_strict", False)
    app = FastAPI()
    app.include_router(record_router.router, prefix="/record")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


def _line(monkeypatch, status: str = "done", after: str | None = None) -> None:
    """Make record:1 resolve to a row with this status; live_undo says `after` once the undo ran."""
    undo = {"tool": UNDO_TOOL, "args": ARGS} if status == "done" else None
    started = []
    real_execute = record_router.execute_tool

    async def undo_target(line_id):
        return {"id": 1, "status": status, "undo": undo}

    async def live_undo(row_id):
        return after if started else None

    async def execute_tool(*args, **kwargs):
        started.append(True)
        return await real_execute(*args, **kwargs)

    monkeypatch.setattr(store, "undo_target", undo_target)
    monkeypatch.setattr(store, "live_undo", live_undo)
    monkeypatch.setattr(record_router, "execute_tool", execute_tool)


@pytest.mark.parametrize(
    ("later", "detail"),
    [
        ("done", "already undone"),
        ("checked", "an undo is still running"),
        (None, "an undo is still running"),
    ],
    ids=["winner-done", "winner-running", "winner-failed"],
)
async def test_the_route_answers_409_to_the_loser_of_the_race_whatever_the_winner_did(
    api, vault, monkeypatch, later, detail
):
    """The tap that loses the index race is a 409, also when the winner already closed failed."""
    _line(monkeypatch, after=later)
    monkeypatch.setattr(store, "open_row", _lost_the_race)

    resp = await api.post("/record/lines/record:1/undo")

    assert resp.status_code == 409
    assert resp.json()["detail"] == detail
    assert vault.unfile_posts() == []


async def test_the_route_answers_409_for_an_approved_filing_that_is_still_running(
    api, vault, monkeypatch
):
    """A release row that is still checked is not a missing undo: 409, not 422."""
    _line(monkeypatch, status="checked")

    resp = await api.post("/record/lines/record:1/undo")

    assert resp.status_code == 409
    assert "filing is still running" in resp.json()["detail"].lower()
    assert vault.unfile_posts() == []


async def test_the_route_answers_422_with_the_vaults_reason_for_a_note_with_no_archive_copy(
    api, vault, monkeypatch
):
    """A vault 400 on un-file means the note can never be undone: 422 with the vault's words."""
    _line(monkeypatch)
    reason = "Homelab/a.md was not filed with an archive copy"
    vault.unfile_reply = httpx.Response(400, json={"detail": reason})

    resp = await api.post("/record/lines/record:1/undo")

    assert resp.status_code == 422
    assert reason in resp.json()["detail"]
    assert len(vault.unfile_posts()) == 1


INBOX_B = "inbox/b.md"


async def test_the_sweep_asks_the_record_about_its_inbox_paths_and_skips_the_note_at_its_version(
    vault, monkeypatch
):
    """The sweep passes its inbox paths and skips a note still at the version an undo put back."""
    vault.notes[INBOX_B] = "buy milk"
    asked = []

    async def undone_notes(*args, **kwargs):
        asked.append(args[0] if args else kwargs["paths"])
        return {SOURCE: version_of(ORIGINAL)}

    monkeypatch.setattr(store, "undone_notes", undone_notes)

    result = await service.sweep_once()

    assert [sorted(paths) for paths in asked] == [[SOURCE, INBOX_B]]
    assert [f["from"] for f in result["filed"]] == [INBOX_B]
    assert [json.loads(r.content)["path"] for r in vault.posts()] == [INBOX_B]
    assert SOURCE in vault.notes


async def test_the_sweep_files_an_undone_note_once_its_version_has_moved_on(vault, monkeypatch):
    """An edit changes the version, so the returned target_version no longer matches."""
    vault.notes[SOURCE] = ORIGINAL + " and the router"

    async def undone_notes(*args, **kwargs):
        return {SOURCE: version_of(ORIGINAL)}

    monkeypatch.setattr(store, "undone_notes", undone_notes)

    result = await service.sweep_once()

    assert [f["from"] for f in result["filed"]] == [SOURCE]


async def test_the_sweep_fails_open_when_the_record_cannot_say(vault, monkeypatch):
    """A failed read of the undone notes logs and files as before."""
    monkeypatch.setattr(store, "undone_notes", _store_is_down)

    result = await service.sweep_once()

    assert [f["from"] for f in result["filed"]] == [SOURCE]
