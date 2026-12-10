"""Card 43022e1a: an automation's gateway call and its two outputs go through the choke point."""

import uuid
from unittest.mock import AsyncMock

import httpx
import pytest

from app import notices
from app.abilities import classification
from app.agent import tools
from app.agent.context import ToolContext
from app.automations import gate, runner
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

    def __init__(
        self, wire: Wire, finished: list, finish_kw: list[dict], send: AsyncMock, patch
    ) -> None:
        self.patch = patch
        self.wire = wire
        self.finished = finished
        self.finish_kw = finish_kw
        self.send = send

    @property
    def status(self) -> str:
        return self.finished[-1]

    async def go(
        self,
        action,
        outputs=None,
        *,
        run_id=None,
        session_id=SID,
        text="All quiet.",
        status="success",
    ):
        self.run_id = run_id or uuid.uuid4()
        self.session_id = session_id

        async def prompt(automation):
            return status, text, session_id

        self.patch.setattr(runner, "_run_prompt", prompt)
        automation = {"id": AUTO, "name": "Brief", "outputs": outputs or {}, "action": action}
        await runner._execute(automation, self.run_id)


@pytest.fixture
def run(monkeypatch) -> Run:
    wire = Wire()
    finished: list[str] = []
    finish_kw: list[dict] = []

    async def finish_run(run_id, status, **kw):
        finished.append(status)
        finish_kw.append(kw)

    send = AsyncMock(return_value=("success", "ok"))
    monkeypatch.setattr(runner.store, "finish_run", finish_run)
    monkeypatch.setattr(runner, "_run_gateway_call", send)
    monkeypatch.setattr(gate, "get_http_client", lambda: wire)
    monkeypatch.setattr(notices, "get_client", lambda: wire)
    monkeypatch.setattr(settings, "automation_alerts", False)
    return Run(wire, finished, finish_kw, send, monkeypatch)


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


async def test_a_get_runs_and_leaves_a_row_under_the_run_id(run, recorded_rows):
    """A read of outside content is on the record, so the run's taint can see it."""
    await run.go(GET_SERVICES)
    run.send.assert_awaited_once_with(GET_SERVICES)
    assert run.status == "success"
    [row] = recorded_rows
    assert row["actor"] == "automation"
    assert row["run_id"] == str(run.run_id)


async def test_a_row_that_cannot_open_means_nothing_is_sent(run, monkeypatch):
    """The record is unavailable, so the write fails closed."""
    monkeypatch.setattr(record_store, "open_row", AsyncMock(side_effect=RuntimeError("db gone")))
    await run.go(POST_NOTIFY)
    run.send.assert_not_awaited()
    assert run.status == "error"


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


HELD_TOOLS = {
    "pushover": ["send_notification"],
    "journal": ["create_journal_entry"],
    "both": ["send_notification", "create_journal_entry"],
}
BOTH_OUTPUTS = {**PUSHOVER, **JOURNAL}


def _hold(monkeypatch, tools_held: list[str]) -> None:
    monkeypatch.setattr(settings, "sensitive_tools", [*settings.sensitive_tools, *tools_held])


def _kinds(run: Run) -> list[str]:
    return [p["kind"] for p in run.wire.sent("/notify")]


async def test_a_get_taints_the_run_so_the_gate_sees_an_outside_read():
    """The GET leaves a row under the run id that run_tainted counts."""
    run_id = uuid.uuid4()
    assert await record_store.run_tainted(str(run_id), None) is False
    await gate.gateway_call(GET_SERVICES, run_id, AsyncMock(return_value=("success", "ok")))
    assert await record_store.run_tainted(str(run_id), None) is True


async def test_a_get_run_downgrades_both_outputs(run, recorded_rows):
    """An automation that read through a GET writes defanged output tagged tainted."""
    run.send.return_value = ("success", URL_TEXT)
    await run.go(GET_SERVICES, BOTH_OUTPUTS, text=URL_TEXT)
    [notice] = run.wire.sent("/notify")
    assert notice["message"] == DEFANGED_TEXT
    [posted] = run.wire.sent("/journal/entries")
    assert posted == _entry(DEFANGED_TEXT, ["automation", "tainted"])
    assert _rows(recorded_rows, "send_notification")[0]["tainted"] is True
    assert _rows(recorded_rows, "create_journal_entry")[0]["tainted"] is True


async def test_a_run_with_no_get_stays_untainted(run, recorded_rows):
    """A write alone is not an outside read: the output goes out unchanged."""
    run.send.return_value = ("success", URL_TEXT)
    await run.go(POST_NOTIFY, BOTH_OUTPUTS, text=URL_TEXT)
    [notice] = run.wire.sent("/notify")
    assert notice["message"] == URL_TEXT
    [posted] = run.wire.sent("/journal/entries")
    assert posted == _entry(URL_TEXT, ["automation"])


async def test_the_taint_read_sees_a_prompt_turns_row_under_its_turn_run_id(run):
    """loop.py opens tool rows under the turn's own run id in the session, not the run's id."""
    turn_run_id = str(uuid.uuid4())
    turn_ctx = ToolContext("automation", str(SID), turn_run_id, True)
    await record_store.open_row(
        turn_ctx,
        "fetch_url",
        {"url": "https://x.example"},
        classification("fetch_url"),
        Decision("allow"),
    )
    await run.go(PROMPT, BOTH_OUTPUTS, text=URL_TEXT)
    [notice] = run.wire.sent("/notify")
    assert notice["message"] == DEFANGED_TEXT
    [posted] = run.wire.sent("/journal/entries")
    assert posted["tags"] == ["automation", "tainted"]


@pytest.mark.parametrize("held", HELD_TOOLS)
async def test_a_held_output_sends_one_needs_approval_alert_naming_the_automation(
    run, monkeypatch, held
):
    """Pryce hears once that an output waits, even though the run itself succeeded."""
    monkeypatch.setattr(settings, "automation_alerts", True)
    _hold(monkeypatch, HELD_TOOLS[held])
    await run.go(PROMPT, BOTH_OUTPUTS, text="All quiet.")
    alerts = [p for p in run.wire.sent("/notify") if p["kind"] == "permission"]
    assert len(alerts) == 1
    assert "Brief" in alerts[0]["title"]


async def test_a_run_with_no_held_output_sends_no_needs_approval_alert(run, monkeypatch):
    """Nothing waits, so the only notice is the routine output."""
    monkeypatch.setattr(settings, "automation_alerts", True)
    await run.go(PROMPT, BOTH_OUTPUTS, text="All quiet.")
    assert _kinds(run) == ["routine"]


@pytest.mark.parametrize("path", ["@evil.example/x", "/a/../b", "no-slash", "/a?next=http://evil"])
async def test_a_get_with_an_unsafe_path_is_refused_at_run_time(run, recorded_rows, path):
    """The save-time path check runs again before the send: no send, a failed row, an error."""
    await run.go({"type": "gateway_call", "method": "GET", "path": path})
    run.send.assert_not_awaited()
    assert run.status == "error"
    [row] = recorded_rows
    assert row["tool"] == "gateway_call"
    assert row["run_id"] == str(run.run_id)
    assert row["status"] == "failed"


@pytest.mark.parametrize("path", ["@evil.example/x", "/a/../b"])
async def test_gateway_call_raises_on_an_unsafe_path_without_sending(path):
    """gate.gateway_call itself refuses the path, whoever calls it."""
    send = AsyncMock(return_value=("success", "ok"))
    with pytest.raises(Exception):
        await gate.gateway_call({"method": "GET", "path": path}, uuid.uuid4(), send)
    send.assert_not_awaited()


@pytest.mark.parametrize("output", ["pushover", "journal"])
async def test_a_block_verdict_never_sends_and_closes_the_row_failed(
    run, recorded_rows, monkeypatch, output
):
    """Only an allow, or a pause that waits for approval, lets an output go out."""
    monkeypatch.setattr(tools, "decide", lambda action: Decision("block", "not today"))
    outputs = {"pushover": PUSHOVER, "journal": JOURNAL}[output]
    await run.go(PROMPT, outputs, text="All quiet.")
    assert run.wire.sent("/notify") == []
    assert run.wire.sent("/journal/entries") == []
    [row] = recorded_rows
    assert row["decision"] == "block"
    assert row["status"] == "failed"


async def test_a_record_failure_on_one_output_keeps_what_was_delivered(run, monkeypatch):
    """Pushover went out; the journal row cannot open. The run keeps its text and delivered."""
    monkeypatch.setattr(settings, "automation_alerts", True)
    opened = record_store.open_row

    async def open_row(ctx, tool, args, c, decision):
        if tool == "create_journal_entry":
            raise RuntimeError("db gone")
        return await opened(ctx, tool, args, c, decision)

    monkeypatch.setattr(record_store, "open_row", open_row)
    await run.go(PROMPT, BOTH_OUTPUTS, text="All quiet.")
    assert _kinds(run) == ["routine"]
    assert run.finish_kw[-1]["output"] == "All quiet."
    assert "pushover" in run.finish_kw[-1]["delivered"]


@pytest.mark.parametrize(
    ("status", "kind", "title"),
    [("success", "routine", "Brief"), ("needs_approval", "permission", "Needs approval: Brief")],
)
async def test_a_held_pushover_carries_its_kind_and_refs(
    run, recorded_rows, memory_record, monkeypatch, status, kind, title
):
    """The held call's args hold what the direct send would have posted besides the text."""
    _hold(monkeypatch, ["send_notification"])
    await run.go(PROMPT, PUSHOVER, text="All quiet.", status=status)
    [row] = _rows(recorded_rows, "send_notification")
    assert row["status"] == "held"
    assert row["args"]["title"] == title
    assert row["args"]["kind"] == kind
    assert row["args"]["refs"] == {"automation": str(AUTO)}
    [approval] = memory_record.approvals.values()
    assert approval["payload"]["args"] == row["args"]


async def test_an_approved_held_pushover_posts_notify_with_its_kind_and_refs(
    run, memory_record, monkeypatch
):
    """Releasing the held call posts /notify as the direct send would have."""
    _hold(monkeypatch, ["send_notification"])
    await run.go(PROMPT, PUSHOVER, text="All quiet.")
    [(approval_id, approval)] = memory_record.approvals.items()
    approval["status"] = "approved"
    monkeypatch.setattr(tools, "get_client", lambda: ReleaseClient(run.wire))
    ctx = ToolContext("automation", str(SID), str(run.run_id), True, approval=approval_id)
    result = await tools.execute_tool("send_notification", approval["payload"]["args"], ctx)
    assert result.status == "success"
    [posted] = run.wire.sent("/notify")
    assert posted["kind"] == "routine"
    assert posted["refs"] == {"automation": str(AUTO)}


async def test_a_held_pushover_from_a_tainted_run_releases_once_with_its_kind_and_refs(
    run, memory_record, monkeypatch
):
    """A tainted run's Pushover was downgraded when held, so its release matches the approval
    and posts kind and refs as fields."""
    _hold(monkeypatch, ["send_notification"])
    run_id = uuid.uuid4()
    await _taint(run_id)
    await run.go(PROMPT, PUSHOVER, run_id=run_id, text="See https://example.com")
    [(approval_id, approval)] = memory_record.approvals.items()
    approval["status"] = "approved"
    monkeypatch.setattr(tools, "get_client", lambda: ReleaseClient(run.wire))
    ctx = ToolContext(
        "automation",
        str(SID),
        str(run_id),
        False,
        approval=approval_id,
        tainted=True,
        releasing=True,
    )
    result = await tools.execute_tool("send_notification", approval["payload"]["args"], ctx)
    assert result.status == "success"
    assert memory_record.approvals[approval_id]["consumed"] is True
    [posted] = run.wire.sent("/notify")
    assert posted["kind"] == "routine"
    assert posted["refs"] == {"automation": str(AUTO)}
    assert "hxxps://example.com" in posted["message"]


class ReleaseClient:
    """The client tools.execute_tool dispatches through, forwarding each request to the wire."""

    def __init__(self, wire: Wire) -> None:
        self.wire = wire

    async def request(self, method, url, json=None, headers=None, timeout=None, params=None):
        return await self.wire.post(url, json=json)


async def test_an_output_send_that_returns_false_closes_the_pushover_row_failed(
    run, recorded_rows, monkeypatch
):
    """The notice was not taken by the gateway, so the row is failed and nothing is delivered."""
    monkeypatch.setattr(notices, "notify_simple", AsyncMock(return_value=False))
    await run.go(PROMPT, PUSHOVER, text="All quiet.")
    [row] = _rows(recorded_rows, "send_notification")
    assert row["status"] == "failed"
    assert run.finish_kw[-1]["delivered"] == []


async def test_an_output_send_that_returns_false_closes_the_journal_row_failed(
    run, recorded_rows, monkeypatch
):
    """The journal answered with an error, so the row is failed and nothing is delivered."""

    async def refuse(url, json=None, headers=None, timeout=None):
        return httpx.Response(500)

    monkeypatch.setattr(run.wire, "post", refuse)
    await run.go(PROMPT, JOURNAL, text="All quiet.")
    [row] = _rows(recorded_rows, "create_journal_entry")
    assert row["status"] == "failed"
    assert run.finish_kw[-1]["delivered"] == []


ERROR_WITH_URL = "gateway returned 500 for http://evil.example/x " + "x" * 2000


async def _alert_directly(run: Run) -> None:
    await runner._alert("run_failed", "Automation failed: Brief", ERROR_WITH_URL, {})


async def _alert_failed_directly(run: Run) -> None:
    await runner._alert_failed(AUTO, "Brief", "failed", ERROR_WITH_URL)


@pytest.mark.parametrize("send_alert", [_alert_directly, _alert_failed_directly])
async def test_the_runners_own_alerts_are_defanged_and_capped_with_no_row_or_approval(
    run, recorded_rows, memory_record, monkeypatch, send_alert
):
    """An error text with a link goes out as hxxp under the cap, and the alert is not recorded."""
    monkeypatch.setattr(settings, "automation_alerts", True)
    await send_alert(run)
    [notice] = run.wire.sent("/notify")
    assert "hxxp://evil.example/x" in notice["message"]
    assert "http://" not in notice["message"]
    assert len(notice["message"]) <= 1024
    assert recorded_rows == []
    assert memory_record.approvals == {}
