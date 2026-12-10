"""Card 43022e1a: an automation's gateway call and its two outputs go through the choke point."""

import uuid
from unittest.mock import AsyncMock

import httpx
import pytest

from app import notices
from app.abilities import classification
from app.agent.context import ToolContext
from app.automations import runner
from app.config import settings
from app.policy import Decision
from app.record import store as record_store

AUTO = uuid.UUID(int=9)
SID = uuid.UUID(int=5)
URL_TEXT = "See https://example.com/a for details"
DEFANGED_TEXT = "See hxxps://example.com/a for details"

POST_OFF_LIST = {"type": "gateway_call", "method": "POST", "path": "/homelab/restart", "body": {}}
POST_NOTIFY = {
    "type": "gateway_call",
    "method": "POST",
    "path": "/notify",
    "body": {"message": "hi"},
}
GET_SERVICES = {"type": "gateway_call", "method": "GET", "path": "/homelab/services"}
PROMPT = {"type": "sazed_prompt", "prompt": "write the brief"}


class Wire:
    """The gateway as the tests see it: every POST captured by path, nothing leaves the process."""

    def __init__(self) -> None:
        self.posts: dict[str, list[dict]] = {}

    async def post(self, url, json=None, headers=None, timeout=None):
        self.posts.setdefault(url.removeprefix(settings.gateway_url), []).append(json)
        return httpx.Response(200, json={"status": 1})

    def sent(self, path: str) -> list[dict]:
        return self.posts.get(path, [])


class Run:
    """What one `_execute` did: the status it finished with and the gateway-call mock."""

    def __init__(self, wire: Wire, finished: list, send: AsyncMock, patch) -> None:
        self.patch = patch
        self.wire = wire
        self.finished = finished
        self.send = send

    @property
    def status(self) -> str:
        return self.finished[-1]

    async def go(self, action, outputs=None, *, run_id=None, session_id=SID, text="All quiet."):
        self.run_id = run_id or uuid.uuid4()
        self.session_id = session_id

        async def prompt(automation):
            return "success", text, session_id

        self.patch.setattr(runner, "_run_prompt", prompt)
        automation = {"id": AUTO, "name": "Brief", "outputs": outputs or {}, "action": action}
        await runner._execute(automation, self.run_id)


@pytest.fixture
def run(monkeypatch) -> Run:
    from app.automations import gate

    wire = Wire()
    finished: list[str] = []

    async def finish_run(run_id, status, **kw):
        finished.append(status)

    send = AsyncMock(return_value=("success", "ok"))
    monkeypatch.setattr(runner.store, "finish_run", finish_run)
    monkeypatch.setattr(runner, "_run_gateway_call", send)
    monkeypatch.setattr(gate, "get_http_client", lambda: wire)
    monkeypatch.setattr(notices, "get_client", lambda: wire)
    monkeypatch.setattr(settings, "automation_alerts", False)
    return Run(wire, finished, send, monkeypatch)


async def _taint(run_id: uuid.UUID) -> None:
    """A fetch_url row under this run id, the way a tainting tool call leaves one."""
    ctx = ToolContext("automation", str(SID), str(run_id), True)
    await record_store.open_row(
        ctx,
        "fetch_url",
        {"url": "https://x.example"},
        classification("fetch_url"),
        Decision("allow"),
    )


def _rows(rows: list[dict], tool: str) -> list[dict]:
    return [r for r in rows if r["tool"] == tool]


async def test_a_post_off_the_allowlist_sends_nothing_and_leaves_a_blocked_row(run, recorded_rows):
    """The allowlist is checked at run time, so an action that skipped validation is stopped."""
    await run.go(POST_OFF_LIST)
    run.send.assert_not_awaited()
    assert run.status == "error"
    [row] = recorded_rows
    assert row["actor"] == "automation"
    assert row["tool"] == "gateway_call"
    assert row["run_id"] == str(run.run_id)
    assert row["decision"] == "block"
    assert row["status"] == "failed"


async def test_an_allowed_write_sends_and_leaves_a_done_row(run, recorded_rows):
    """POST /notify passes the allowlist, runs once and closes its row done."""
    await run.go(POST_NOTIFY)
    run.send.assert_awaited_once_with(POST_NOTIFY)
    assert run.status == "success"
    [row] = recorded_rows
    assert row["actor"] == "automation"
    assert row["tool"] == "gateway_call"
    assert row["run_id"] == str(run.run_id)
    assert row["args"] == {"method": "POST", "path": "/notify", "body": {"message": "hi"}}
    assert row["decision"] == "allow"
    assert row["status"] == "done"


async def test_a_send_that_raises_leaves_a_failed_row(run, recorded_rows):
    """The row opens before the send, so a failed send is on the record."""
    run.send.side_effect = RuntimeError("gateway returned 500")
    await run.go(POST_NOTIFY)
    assert run.status == "error"
    [row] = recorded_rows
    assert row["tool"] == "gateway_call"
    assert row["decision"] == "allow"
    assert row["status"] == "failed"


async def test_a_get_runs_and_leaves_no_row(run, recorded_rows):
    """A read has no row, like a read tool."""
    await run.go(GET_SERVICES)
    run.send.assert_awaited_once_with(GET_SERVICES)
    assert run.status == "success"
    assert recorded_rows == []


async def test_a_row_that_cannot_open_means_nothing_is_sent(run, recorded_rows, monkeypatch):
    """The record is unavailable, so the write fails closed."""
    monkeypatch.setattr(record_store, "open_row", AsyncMock(side_effect=RuntimeError("db gone")))
    await run.go(POST_NOTIFY)
    run.send.assert_not_awaited()
    assert run.status == "error"
    assert recorded_rows == []


JOURNAL = {"journal": {"category": "personal", "subcategory": "Automations"}}


def _entry(body: str, tags: list[str]) -> dict:
    return {
        "category": "personal",
        "subcategory": "Automations",
        "title": "Brief",
        "body": body,
        "tags": tags,
    }


async def test_an_untainted_journal_output_posts_unchanged_and_leaves_a_done_row(
    run, recorded_rows
):
    """No taint: the entry is the run's text tagged automation, and the row is a self write."""
    await run.go(PROMPT, JOURNAL, text=URL_TEXT)
    assert run.wire.sent("/journal/entries") == [_entry(URL_TEXT, ["automation"])]
    [row] = _rows(recorded_rows, "create_journal_entry")
    assert row["actor"] == "automation"
    assert row["run_id"] == str(run.run_id)
    assert row["session_id"] == str(SID)
    assert row["tainted"] is False
    assert row["status"] == "done"


async def test_a_tainted_journal_output_is_defanged_and_tagged(run, recorded_rows):
    """A run that fetched untrusted content writes a defanged entry tagged tainted."""
    run_id = uuid.uuid4()
    await _taint(run_id)
    await run.go(PROMPT, JOURNAL, run_id=run_id, text=URL_TEXT)
    [posted] = run.wire.sent("/journal/entries")
    assert posted == _entry(DEFANGED_TEXT, ["automation", "tainted"])
    [row] = _rows(recorded_rows, "create_journal_entry")
    assert row["tainted"] is True
    assert row["args"] == posted
    assert row["status"] == "done"


async def test_taint_is_read_once_with_the_runs_session(run, monkeypatch):
    """One read of the run's taint, scoped to the session its prompt ran in."""
    spy = AsyncMock(return_value=False)
    monkeypatch.setattr(record_store, "run_tainted", spy)
    await run.go(PROMPT, {**JOURNAL, "pushover": {"title": "Brief"}})
    spy.assert_awaited_once()
    args = spy.await_args.args + tuple(spy.await_args.kwargs.values())
    assert [str(a) for a in args] == [str(run.run_id), str(SID)]


async def test_an_unreadable_taint_tags_the_entry_tainted(run, monkeypatch):
    """run_tainted answers True when it cannot read; the entry is then treated as tainted."""
    monkeypatch.setattr(record_store, "run_tainted", AsyncMock(return_value=True))
    await run.go(PROMPT, JOURNAL, text=URL_TEXT)
    [posted] = run.wire.sent("/journal/entries")
    assert posted["tags"] == ["automation", "tainted"]


PUSHOVER = {"pushover": {"title": "Brief"}}


async def test_an_untainted_pushover_sends_routine_unchanged_and_leaves_a_done_row(
    run, recorded_rows
):
    """The notice keeps its kind, title, text and automation ref, recorded as send_notification."""
    await run.go(PROMPT, PUSHOVER, text=URL_TEXT)
    assert run.wire.sent("/notify") == [
        {
            "kind": "routine",
            "title": "Brief",
            "message": URL_TEXT,
            "refs": {"automation": str(AUTO)},
        }
    ]
    [row] = _rows(recorded_rows, "send_notification")
    assert row["actor"] == "automation"
    assert row["run_id"] == str(run.run_id)
    assert row["args"] == {"title": "Brief", "message": URL_TEXT}
    assert row["tainted"] is False
    assert row["status"] == "done"


async def test_a_tainted_pushover_is_defanged_and_keeps_its_kind_and_refs(run, recorded_rows):
    """A tainted run's notice has its links defanged and still opens the automation."""
    run_id = uuid.uuid4()
    await _taint(run_id)
    await run.go(PROMPT, PUSHOVER, run_id=run_id, text=URL_TEXT)
    assert run.wire.sent("/notify") == [
        {
            "kind": "routine",
            "title": "Brief",
            "message": DEFANGED_TEXT,
            "refs": {"automation": str(AUTO)},
        }
    ]
    [row] = _rows(recorded_rows, "send_notification")
    assert row["tainted"] is True
    assert row["args"]["message"] == DEFANGED_TEXT
    assert row["status"] == "done"


async def test_a_sensitive_pushover_is_held_and_not_sent(
    run, recorded_rows, memory_record, monkeypatch
):
    """With send_notification in sensitive_tools the output waits for approval."""
    monkeypatch.setattr(
        settings, "sensitive_tools", [*settings.sensitive_tools, "send_notification"]
    )
    await run.go(PROMPT, PUSHOVER, text="All quiet.")
    assert run.wire.sent("/notify") == []
    [row] = _rows(recorded_rows, "send_notification")
    assert row["status"] == "held"
    assert row["decision"] == "pause"
    [approval] = memory_record.approvals.values()
    assert approval["payload"]["actor"] == "automation"
    assert approval["payload"]["tool"] == "send_notification"
