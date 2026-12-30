"""Automation scheduler and executor.

The scheduler wakes every 30s, claims due rows (store.claim_due advances next_run_at first, so a
slot never fires twice), and runs each in its own task. A slot more than CATCH_UP late (Sazed
was down) is recorded as 'missed' instead of firing a burst of stale runs.

Prompt actions run through the normal agent loop with interactive=True in a fresh session per run:
a call that needs Pryce becomes a held action and the run ends 'needs_approval' rather than running
unattended, and a fresh session means no later prompt can accidentally approve an earlier run's
action.
"""

import asyncio
import logging
import re
import uuid
from collections.abc import Awaitable
from datetime import UTC, datetime, timedelta
from typing import Any

from app import spend_alert
from app.agent import tools as agent_tools
from app.agent.context import ToolContext
from app.automations import gate, store
from app.buzzes import service as buzzes
from app.config import settings
from app.http_client import get_client as get_http_client
from app.notices import NoticeKind, notify_simple
from app.record import store as record_store

logger = logging.getLogger(__name__)

POLL_SECONDS = 30
CATCH_UP = timedelta(minutes=15)
NOTHING = "NOTHING"
ALERT_LOST = "alert not delivered"
_NOTHING_HINT = (
    "\n\nIf there is nothing worth telling me, reply with exactly NOTHING and nothing else."
)

_task: asyncio.Task | None = None
_running: set[uuid.UUID] = set()  # automation ids with a run in flight
_run_tasks: set[asyncio.Task] = set()  # strong refs so runs aren't garbage-collected


# ---------------------------------------------------------------- execution


async def trigger_run(automation: dict[str, Any], triggered_by: str) -> uuid.UUID | None:
    """Start a run in the background. Returns the run id, or None if one is already running."""
    if automation["id"] in _running:
        return None
    run_id = await store.start_run(automation["id"], triggered_by)
    _running.add(automation["id"])
    task = asyncio.create_task(_execute(automation, run_id))
    _run_tasks.add(task)
    task.add_done_callback(_run_tasks.discard)
    return run_id


async def trigger_resume(approval: dict[str, Any]) -> uuid.UUID | None:
    """Continue an agent run Pryce approved (approvals table). Returns its run id, or None if
    the automation is gone or already running."""
    run_id = uuid.UUID(approval["payload"]["run_id"])
    automation = await store.automation_for_run(run_id)
    if automation is None or automation["id"] in _running:
        return None
    await store.reopen_run(run_id)
    _running.add(automation["id"])
    task = asyncio.create_task(_execute(automation, run_id, resume=approval))
    _run_tasks.add(task)
    task.add_done_callback(_run_tasks.discard)
    return run_id


async def _execute(
    automation: dict[str, Any], run_id: uuid.UUID, resume: dict[str, Any] | None = None
) -> None:
    name = automation["name"]
    outputs = automation["outputs"] or {}
    told = False
    try:
        if (
            automation["action"]["type"] in ("sazed_prompt", "agent")
            and resume is None
            and await spend_alert.over_stop()
        ):
            await spend_alert.announce_stop()
            await store.finish_run(run_id, "skipped", output=spend_alert.STOP_SKIP)
            return
        notify_text = None
        notify_refs: dict[str, str] | None = None
        if automation["action"]["type"] == "sazed_prompt":
            status, text, session_id = await _run_prompt(automation)
        elif automation["action"]["type"] == "job":
            status, text, notify_text, notify_refs = await _run_job(automation["action"], run_id)
            session_id = None
        elif automation["action"]["type"] == "agent":
            from app.agents import runner as agents  # lazy, like the job import below

            if resume:
                outcome = await agents.resume(resume)
            else:
                outcome = await agents.run(automation["action"], run_id)
            status, text = outcome.status, outcome.text
            notify_text, notify_refs = outcome.notify_text, outcome.notify_refs
            session_id = None
        else:
            status, text = await gate.gateway_call(automation["action"], run_id, _run_gateway_call)
            session_id = None
        refs = {**(notify_refs or {}), "automation": str(automation["id"])}
        delivered: list[str] = []
        if status in ("success", "needs_approval"):
            tainted = bool(outputs) and await record_store.run_tainted(
                str(run_id), None if session_id is None else str(session_id)
            )
            delivered = await _deliver(
                name,
                outputs,
                text,
                refs,
                ctx=gate.context(run_id, session_id, tainted),
                needs_approval=status == "needs_approval",
                notify_text=notify_text,
            )
            told = "pushover" in delivered
        if status == "needs_approval" and not told:
            # Always say when a run is parked on an approval, even with Pushover output off;
            # otherwise it waits silently until someone opens the Automations page.
            told = await _alert(
                "permission",
                f"Needs approval: {name}",
                await _held_body(session_id)
                if session_id is not None
                else "A step is waiting for your OK. Open the run in Sazed (Automations, Runs).",
                refs,
            )
        await store.finish_run(
            run_id, status, output=text[:8000], session_id=session_id, delivered=delivered
        )
        if status in ("success", "needs_approval", "skipped"):
            await buzzes.cleared(["run_failed"], f"automation:{automation['id']}")
        if status == "needs_approval" and session_id is not None:
            await _settle_held(session_id)
        logger.info("Automation '%s' finished: %s", name, status)
    except Exception as e:
        logger.exception("Automation '%s' failed", name)
        error = f"{type(e).__name__}: {e}"[:2000]
        # pinned by test_no_second_message_when_recording_fails_after_delivery
        if not told:
            error = await _alert_failed(automation["id"], name, "failed", error)
        for attempt in range(2):
            try:
                await store.finish_run(run_id, "error", error=error)
                break
            except Exception:
                logger.exception("Could not record failed run %s (try %d)", run_id, attempt + 1)
    finally:
        _running.discard(automation["id"])


async def _held_body(session_id: uuid.UUID) -> str:
    """The alert text for a run held on actions: the tools that wait, or a general line."""
    try:
        held = await record_store.held_tools(str(session_id))
    except Exception:
        logger.exception("Could not list the held actions of session %s", session_id)
        held = []
    if not held:
        return "An action is held for your approval."
    return f"Held for your approval: {', '.join(held)}"


async def _settle_held(session_id: uuid.UUID) -> None:
    """Settle a run whose held actions were answered before it was recorded as waiting."""
    try:
        await store.settle_held_run(str(session_id))
    except Exception:
        logger.exception("Could not settle the held actions of session %s", session_id)


async def _run_prompt(automation: dict[str, Any]) -> tuple[str, str, uuid.UUID]:
    from app.agent.loop import run_turn  # lazy: the agent loop imports the tool registry

    outputs = automation["outputs"] or {}
    prompt = automation["action"]["prompt"]
    if outputs.get("skip_if_nothing"):
        prompt += _NOTHING_HINT
    session_id, text = await run_turn(
        None,
        prompt,
        timezone=automation["trigger"].get("timezone"),
        interactive=True,
        session_type="automation",
        by_sazed=True,
    )
    sid = uuid.UUID(session_id)
    if await record_store.held_count(str(sid)):
        return "needs_approval", text, sid
    if outputs.get("skip_if_nothing") and text.strip().rstrip(".").upper() == NOTHING:
        return "skipped", text, sid
    return "success", text, sid


async def _run_job(
    action: dict[str, Any], run_id: uuid.UUID
) -> tuple[str, str, str | None, dict[str, str]]:
    """Run a worker job and wait for it. Returns (status, full text, short gist, link refs)."""
    from app.jobs import service as jobs  # lazy: avoids an import cycle at startup

    requested_by = f"automation-run:{run_id}"  # capped like all automation work
    kind = action["kind"]
    if kind == "research":
        job = await jobs.create_research(
            action["input"],
            action.get("depth") or "quick",
            requested_by,
            save_to_kb=bool(action.get("save_to_kb")),
        )
    elif kind == "second_opinion":
        job = await jobs.create_second_opinion(action["input"], requested_by)
    else:
        job = await jobs.create_code_task(
            action["repo"], action["input"], action.get("mode") or "review", requested_by
        )
    if job["status"] == "needs_approval":
        return (
            "needs_approval",
            f"Job {job['id']} ({job['title']}) is waiting for your approval in Jobs.",
            "Waiting for your approval in Sazed (Automations, Jobs).",
            {"job": str(job["id"])},
        )
    timeout = int((job.get("params") or {}).get("timeout_s", 300)) + 300
    done = await jobs.wait_for(job["id"], timeout)
    if done is None:
        raise RuntimeError(f"job {job['id']} didn't finish within {timeout}s")
    if done["status"] == "needs_input":
        # The worker stopped to ask; the run waits on Pryce like an approval would.
        question = (done.get("meta") or {}).get("question") or "(no question text)"
        return (
            "needs_approval",
            f"Job {done['id']} ({done['title']}) is waiting for your answer: {question}",
            "Waiting for your answer in Sazed (Jobs).",
            {"job": str(done["id"])},
        )
    if done["status"] == "paused":
        # Stopped before finishing with its work saved (plans/10 P1.7): the run waits on a resume.
        reason = ((done.get("meta") or {}).get("pause_reason") or "stopped").replace("_", " ")
        return (
            "needs_approval",
            f"Job {done['id']} ({done['title']}) paused ({reason}); its work so far is saved. "
            "Resume it in Sazed (Jobs).",
            "Paused; resume it in Sazed (Jobs).",
            {"job": str(done["id"])},
        )
    if done["status"] != "succeeded":
        raise RuntimeError(f"job {done['id']} {done['status']}: {done.get('error') or ''}")
    result = done.get("result") or ""
    return "success", result, jobs.gist(result), {"job": str(done["id"])}


async def _run_gateway_call(action: dict[str, Any]) -> tuple[str, str]:
    resp = await get_http_client().request(
        action["method"],
        f"{settings.gateway_url}{action['path']}",
        json=action.get("body") if action["method"] != "GET" else None,
        headers={"X-API-Key": settings.gateway_api_key},
        timeout=120.0,
    )
    if not resp.is_success:
        raise RuntimeError(f"gateway returned {resp.status_code}: {resp.text[:300]}")
    return "success", resp.text


# ---------------------------------------------------------------- outputs


def _plain(text: str) -> str:
    """Markdown → plain text for Pushover (it renders neither markdown nor long text)."""
    text = re.sub(r"\*{1,3}(.+?)\*{1,3}", r"\1", text)
    text = re.sub(r"`(.+?)`", r"\1", text)
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*[-*+]\s+", "• ", text, flags=re.MULTILINE)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


async def _alert(kind: NoticeKind, title: str, message: str, refs: dict[str, str]) -> bool:
    """Deterministic alert about the run itself (not its output), sent whatever the outputs say.
    True when it reached the gateway."""
    if not settings.automation_alerts:
        return False
    text = agent_tools.downgrade_notification({"title": title, "message": message})
    try:
        about = [f"automation:{refs['automation']}"] if "automation" in refs else None
        return await notify_simple(
            kind, text["title"], text["message"], refs, retry=True, subjects=about
        )
    except Exception:
        logger.exception("Alert raised: %s", title)
        return False


async def _alert_failed(automation_id: uuid.UUID, name: str, verb: str, error: str) -> str:
    """Alert a failed run; return its error text, marked ALERT_LOST if the alert was lost."""
    if not settings.automation_alerts:
        return error
    if await _alert(
        "run_failed",
        f"Automation {verb}: {name}",
        error[:500],
        {"automation": str(automation_id)},
    ):
        return error
    logger.error("Failure alert for automation '%s' was not delivered", name)
    return f"{error} [{ALERT_LOST}]"


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _run_tasks.add(task)
    task.add_done_callback(_run_tasks.discard)


async def _attempt(output: str, sending: Awaitable[str]) -> str:
    """One output's outcome; a failure to send or record it is logged and does not end the run."""
    try:
        return await sending
    except Exception:
        logger.exception("Output %s was not delivered", output)
        return "failed"


async def _deliver(
    name: str,
    outputs: dict,
    text: str,
    refs: dict[str, str],
    ctx: ToolContext,
    needs_approval: bool,
    notify_text: str | None = None,
) -> list[str]:
    """Send a run's output. Pushover gets the short version (a job's gist) when there is one;
    the journal always gets the full text."""
    delivered: list[str] = []
    held = False
    if pushover := outputs.get("pushover"):
        title = pushover.get("title") or name
        if needs_approval:
            title = f"Needs approval: {title}"
        kind: NoticeKind = "permission" if needs_approval else "routine"
        outcome = await _attempt(
            "pushover", gate.send_pushover(ctx, kind, title, notify_text or _plain(text), refs)
        )
        if outcome == "sent":
            delivered.append("pushover")
        held = outcome == "held"
    if journal := outputs.get("journal"):
        entry = {
            "category": journal.get("category", "personal"),
            "subcategory": journal.get("subcategory", "Automations"),
            "title": name,
            "body": text,
            "tags": ["automation"],
        }
        outcome = await _attempt("journal", gate.write_journal(ctx, entry))
        if outcome == "sent":
            delivered.append("journal")
        held = held or outcome == "held"
    if held and not needs_approval:
        await _alert(
            "permission",
            f"Needs approval: {name}",
            "An output is waiting for your OK. Open the run in Sazed (Automations, Runs).",
            refs,
        )
    return delivered


# ---------------------------------------------------------------- scheduler


async def _tick() -> None:
    now = datetime.now(UTC)
    for automation, scheduled_for in await store.claim_due(now):
        if now - scheduled_for > CATCH_UP:
            error = f"was due {scheduled_for.isoformat()}"
            run_id = await store.record_missed(automation["id"], error)
            _spawn(_alert_missed(automation, run_id, error))
            continue
        await trigger_run(automation, "schedule")


async def _alert_missed(automation: dict[str, Any], run_id: uuid.UUID, error: str) -> None:
    noted = await _alert_failed(automation["id"], automation["name"], "missed", error)
    if noted != error:
        try:
            await store.set_error(run_id, noted)
        except Exception:
            logger.exception("Could not record lost alert on run %s", run_id)


async def _alert_stale(runs: list[dict[str, Any]]) -> None:
    for run in runs:
        error = await _alert_failed(
            run["automation_id"], run["name"], "interrupted", store.STALE_ERROR
        )
        if error != store.STALE_ERROR:
            try:
                await store.set_error(run["id"], error)
            except Exception:
                logger.exception("Could not record lost alert on run %s", run["id"])


async def _loop() -> None:
    while True:
        try:
            await _tick()
        except Exception:
            logger.exception("Automation scheduler tick failed")
        await asyncio.sleep(POLL_SECONDS)


async def start() -> None:
    global _task
    if not settings.automations_scheduler or not settings.database_url:
        logger.info("Automation scheduler disabled")
        return
    # Automations must never stop Sazed from booting: if the tables are missing (e.g. a database
    # whose migration tracker skipped 003), log it and run without the scheduler.
    try:
        stale = await store.mark_stale_runs()
    except Exception:
        logger.exception("Automation scheduler not started: automation tables unavailable")
        return
    _spawn(_alert_stale(stale))
    _task = asyncio.create_task(_loop())
    logger.info("Automation scheduler started (every %ss)", POLL_SECONDS)


async def stop() -> None:
    if _task is not None:
        _task.cancel()
