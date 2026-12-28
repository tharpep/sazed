"""GET /board/live: the payload the console's live board panel polls."""

import asyncio
import logging
import math
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

from app.automations import store as automations
from app.board import command, dispatch, plans, projects
from app.board import store as board_store
from app.jobs import store as jobs
from app.record import store as record
from app.sessions import store as sessions

logger = logging.getLogger(__name__)
T = TypeVar("T")

SOURCES = (
    "command",
    "session_events",
    "job_events",
    "dispatch_steps",
    "automations",
    "held",
    "confirmations",
    "projects",
    "plans",
    "recent",
)
PULSE_BUCKETS = 12
PULSE_WIDTH_S = 25
MAPS_SHOWN = 6
TITLE_CHARS = 200
RECENT_HOURS = 24
RECENT_SHOWN = 8
BLOCKING_NEXT = ("Approve the job", "Answer its question")
READS_AT_ONCE = 4
JOB_OUTCOMES = {"succeeded": "done", "failed": "failed", "timed_out": "timed_out"}
RUN_OUTCOMES = {"success": "done", "error": "failed"}


def _now() -> datetime:
    return datetime.now(UTC)


def pulse_boundary(now: datetime, width_s: float = PULSE_WIDTH_S) -> float:
    """The next multiple of `width_s` in epoch seconds at or after `now`."""
    return math.ceil(now.timestamp() / width_s) * width_s


def pulse(
    timestamps: Iterable[float | datetime],
    now: datetime,
    buckets: int = PULSE_BUCKETS,
    width_s: float = PULSE_WIDTH_S,
) -> list[int]:
    """Timestamps up to `now` counted into `buckets` windows ending at the next boundary."""
    counts = [0] * buckets
    end = pulse_boundary(now, width_s)
    cutoff = now.timestamp()
    for ts in timestamps:
        at = ts.timestamp() if isinstance(ts, datetime) else ts
        age = end - at
        if at <= cutoff and 0 <= age < buckets * width_s:
            counts[buckets - 1 - math.floor(age / width_s)] += 1
    return counts


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _line(text: str | None, fallback: str) -> str:
    """The first non-empty line of `text`, cut short."""
    lines = (text or "").strip().splitlines()
    return (lines[0].strip() if lines else fallback)[:TITLE_CHARS] or fallback


def _needs(
    cmd: dict[str, Any], held: list[dict[str, Any]], confirmations: int
) -> list[dict[str, Any]]:
    found: list[tuple[bool, datetime, dict[str, Any]]] = []

    def add(kind, title, source, since, ref, blocking=True):
        entry = {
            "kind": kind,
            "title": title,
            "source": source,
            "since": None,
            "ref": ref,
            "blocking": blocking,
        }
        found.append((blocking, since, entry))

    for s in cmd["sessions"]:
        if s["question"] and s["state"] != "ended":
            q = s["question"]
            source = s["repo"] or (s["card"] or {}).get("title") or "session"
            ref = {"session_id": s["session_id"], "agent_id": q["agent_id"]}
            add("question", _line(q["text"], "A question"), source, q["asked_at"], ref)
    for h in held:
        add("held", h["title"], "Held action", h["created_at"], {"approval_id": h["id"]})
    for n in cmd["needs"]:
        if n["kind"] == "dispatch":
            add("dispatch", n["title"], n["repo"] or "dispatch", n["updated_at"], {"id": n["id"]})
        elif n.get("question"):
            ref = {"card_id": n["id"], "job_id": n["job_id"]}
            add("job", _line(n["question"], n["title"]), n["title"], n["updated_at"], ref)
        else:
            ref = {"card_id": n["id"]}
            add("card", n["next"], n["title"], n["updated_at"], ref, n["next"] in BLOCKING_NEXT)
    for c in cmd["plans_to_approve"]:
        ref = {"card_id": c["id"], "plan_id": c["plan_id"]}
        add("plan", c["title"], c["repo"] or "plan", c["updated_at"], ref, blocking=False)
    found.sort(key=lambda item: (not item[0], item[1]))
    entries = [{**entry, "since": _iso(since)} for _, since, entry in found]
    if confirmations > 0:
        entries.append(
            {
                "kind": "confirmations",
                "title": f"{confirmations} confirmations wait in chat",
                "source": "Chat",
                "since": None,
                "ref": {},
                "blocking": False,
            }
        )
    return entries


def _session_name(repo: str | None, branch: str | None) -> str:
    return f"{repo or ''} {branch or ''}".strip()


def _unit(kind, unit_id, title, now, **fields) -> tuple[datetime, dict[str, Any]]:
    """A running unit and the moment it was last active, which orders the list."""
    last = fields.pop("last")
    started = fields.pop("started")
    return last, {
        "kind": kind,
        "id": unit_id,
        "title": title,
        "project": fields.pop("project", None),
        "doing": fields.pop("doing", None),
        "elapsed_s": max(0, int((now - started).total_seconds())),
        "quiet": fields.pop("quiet", False),
        "quiet_s": max(0, int((now - last).total_seconds())),
        "status": fields.pop("status", "running"),
        "pulse": fields.pop("pulse", [0] * PULSE_BUCKETS),
        "has_activity_data": fields.pop("has_activity_data", True),
    }


def _moment(value: float | datetime) -> datetime:
    return value if isinstance(value, datetime) else datetime.fromtimestamp(value, UTC)


def _running(
    cmd: dict[str, Any],
    session_events: list[dict[str, Any]],
    job_events: dict[str, list[dict[str, Any]]],
    dispatch_steps: dict[str, list[dict[str, Any]]],
    automation_runs: list[dict[str, Any]],
    now: datetime,
    failed: frozenset[str] = frozenset(),
) -> tuple[list[dict[str, Any]], int, datetime | None]:
    """The running units latest first, the paused-session count and the newest unit activity."""
    by_session: dict[str, list[float]] = defaultdict(list)
    for e in session_events:
        by_session[e["session_id"]].append(e["ts"])
    units = []
    seen: list[datetime] = []
    paused = 0
    for s in cmd["sessions"]:
        if s["state"] == "ended" or s["question"]:
            continue
        if s["status"] == "idle":
            paused += 1
            continue
        card = s["card"] if s["card"] and s["card"]["stage"] != "done" else None
        name = card["title"] if card else _session_name(s["repo"], s["branch"])
        seen.append(max([s["last_heard_at"], *map(_moment, by_session[s["session_id"]])]))
        units.append(
            _unit(
                "session",
                s["session_id"],
                name or "session",
                now,
                project=(s["project"] or {}).get("slug"),
                doing=s["doing"],
                started=s["working_since"],
                last=s["last_heard_at"],
                quiet=s["status"] == "not_heard_from",
                status=s["status"],
                pulse=pulse(by_session[s["session_id"]], now),
                has_activity_data="session_events" not in failed,
            )
        )
    for w in cmd["working"]:
        if w["kind"] == "job":
            started = datetime.fromtimestamp(now.timestamp() - w["elapsed_s"], UTC)
            times = [e["at"] for e in job_events.get(w["job_id"], [])]
            units.append(
                _unit(
                    "job",
                    w["job_id"],
                    w["title"],
                    now,
                    doing=w["steps"][0] if w["steps"] else None,
                    started=started,
                    last=max(times, default=started),
                    status=w["status"],
                    pulse=pulse(times, now),
                    has_activity_data="job_events" not in failed,
                )
            )
            seen.append(units[-1][0])
        else:
            unit_id = f"{w['plan']}:{w['task']}"
            started = _moment(w["running_since"])
            times = [s["ts"] for s in dispatch_steps.get(unit_id, [])]
            units.append(
                _unit(
                    "dispatch",
                    unit_id,
                    w["title"],
                    now,
                    doing=w["line"] or (w["steps"][0] if w["steps"] else None),
                    started=started,
                    last=max(map(_moment, times), default=w["heartbeat_at"] or started),
                    pulse=pulse(times, now),
                    has_activity_data="dispatch_steps" not in failed,
                )
            )
            seen.append(units[-1][0])
    for r in automation_runs:
        units.append(
            _unit(
                "automation",
                r["id"],
                r["name"],
                now,
                started=r["started_at"],
                last=r["started_at"],
                has_activity_data=False,
            )
        )
        seen.append(r["started_at"])
    units.sort(key=lambda pair: (pair[1]["quiet"], -pair[0].timestamp()))
    return [unit for _, unit in units], paused, max(seen, default=None)


def _project(row: dict[str, Any]) -> dict[str, Any]:
    steps = row["workstreams"]
    ordered = sorted(steps, key=lambda w: w["position"])
    current = next((w for w in ordered if w["status"] in ("needs_me", "in_flight")), None) or next(
        (w for w in ordered if w["status"] == "next"), None
    )
    if current is None:
        state, step = "quiet", None
    else:
        progress = current["progress"]
        state = (
            "needs_you"
            if progress["needs_me"]
            else "running"
            if progress["in_flight"]
            else "ready"
            if progress["next"]
            else "quiet"
        )
        step = {
            "position": current["position"],
            "title": current["title"],
            "done": progress["done"],
            "total": progress["total"],
        }
    return {"slug": row["slug"], "title": row["title"], "state": state, "step": step}


def _maps(plan_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    active = [p for p in plan_rows if p["state"] == "active"]
    active.sort(key=lambda p: p["last_saved_at"] or datetime.min.replace(tzinfo=UTC), reverse=True)
    return [
        {"slug": p["slug"], "title": p["title"], "updated_at": _iso(p["last_saved_at"])}
        for p in active[:MAPS_SHOWN]
    ]


def _recent(rows: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    cutoff = now - timedelta(hours=RECENT_HOURS)
    fresh = sorted(
        (r for r in rows if r["finished_at"] >= cutoff),
        key=lambda r: r["finished_at"],
        reverse=True,
    )
    return [{**r, "finished_at": _iso(r["finished_at"])} for r in fresh[:RECENT_SHOWN]]


def _recent_rows(
    job_rows: list[dict[str, Any]],
    run_rows: list[dict[str, Any]],
    session_rows: list[dict[str, Any]],
    dispatch_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Each finished unit as a recent row, leaving out outcomes that are not a result and
    sessions with no name."""

    def row(kind, unit_id, title, outcome, finished_at, project=None):
        return {
            "kind": kind,
            "id": unit_id,
            "title": title,
            "outcome": outcome,
            "finished_at": finished_at,
            "project": project,
        }

    rows = [
        row("job", str(j["id"]), j["title"], JOB_OUTCOMES[j["status"]], j["finished_at"])
        for j in job_rows
        if j["status"] in JOB_OUTCOMES
    ]
    rows += [
        row("automation", r["id"], r["name"], RUN_OUTCOMES[r["status"]], r["finished_at"])
        for r in run_rows
        if r["status"] in RUN_OUTCOMES
    ]
    rows += [
        row(
            "session",
            e["session_id"],
            name,
            "done",
            e["ended_at"],
        )
        for e in session_rows
        if (name := e["card_title"] or _session_name(e["repo"], e["branch"]))
    ]
    rows += [
        row(
            "dispatch",
            f"{d['plan']}:{d['task']}",
            d["title"],
            JOB_OUTCOMES[d["state"]],
            d["finished_at"],
            d["project"],
        )
        for d in dispatch_rows
        if d["state"] in JOB_OUTCOMES
    ]
    return rows


def assemble(
    *,
    command: dict[str, Any],
    session_events: list[dict[str, Any]],
    job_events: dict[str, list[dict[str, Any]]],
    dispatch_steps: dict[str, list[dict[str, Any]]],
    automation_runs: list[dict[str, Any]],
    held: list[dict[str, Any]],
    confirmations: int,
    projects: list[dict[str, Any]],
    plans: list[dict[str, Any]],
    now: datetime,
    degraded: list[str] | None = None,
    recent: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    running, paused, last_event = _running(
        command,
        session_events,
        job_events,
        dispatch_steps,
        automation_runs,
        now,
        frozenset(degraded or []),
    )
    return {
        "now": now.isoformat(),
        "pulse_end": datetime.fromtimestamp(pulse_boundary(now), UTC).isoformat(),
        "needs_you": _needs(command, held, confirmations),
        "running": running,
        "paused_sessions": paused,
        "recent": _recent(recent or [], now),
        "last_event_at": _iso(last_event),
        "projects": [_project(p) for p in projects if p["tier"] == "active"],
        "maps": _maps(plans),
        "degraded": degraded or [],
    }


async def _read(
    source: str, read: Awaitable[T], empty: T, failed: set[str], gate: asyncio.Semaphore
) -> T:
    """What `read` returns, or `empty` once it fails, with the failure logged and recorded. At most
    the gate's width of reads run at once."""
    try:
        async with gate:
            return await read
    except Exception:
        logger.warning(
            "live board source %s failed; its part of the panel is empty", source, exc_info=True
        )
        failed.add(source)
        return empty


async def summary() -> dict[str, Any]:
    failed: set[str] = set()
    gate = asyncio.Semaphore(READS_AT_ONCE)
    cmd = await _read(
        "command",
        command.summary(),
        {"needs": [], "working": [], "sessions": [], "plans_to_approve": []},
        failed,
        gate,
    )
    live_sessions = [s["session_id"] for s in cmd["sessions"] if s["state"] != "ended"]
    job_ids = [uuid.UUID(w["job_id"]) for w in cmd["working"] if w["kind"] == "job"]
    starts = {
        (w["plan"], w["task"]): w["running_since"]
        for w in cmd["working"]
        if w["kind"] == "dispatch"
    }
    since = _now().timestamp() - PULSE_BUCKETS * PULSE_WIDTH_S
    starts = {key: max(start, since) for key, start in starts.items()}
    reads: dict[str, Awaitable[Any]] = {
        "session_events": _read(
            "session_events", sessions.events_since(live_sessions, since), [], failed, gate
        ),
        "job_events": _read(
            "job_events",
            jobs.event_times_since(job_ids, datetime.fromtimestamp(since, UTC)),
            [],
            failed,
            gate,
        ),
        "automations": _read("automations", automations.running_runs(), [], failed, gate),
        "held": _read("held", record.pending_held(), [], failed, gate),
        "confirmations": _read("confirmations", record.confirmations_pending(), 0, failed, gate),
        "projects": _read("projects", projects.list_projects(), [], failed, gate),
        "plans": _read("plans", plans.list_plans(state="active"), [], failed, gate),
        "recent_jobs": _read("recent", board_store.finished_since(RECENT_HOURS), [], failed, gate),
        "recent_runs": _read("recent", automations.finished_runs(RECENT_HOURS), [], failed, gate),
        "recent_sessions": _read("recent", sessions.ended_since(RECENT_HOURS), [], failed, gate),
        "recent_dispatch": _read("recent", dispatch.finished_since(RECENT_HOURS), [], failed, gate),
    }
    if starts:
        reads["dispatch_steps"] = _read(
            "dispatch_steps", dispatch.steps_since(starts), {}, failed, gate
        )
    found = dict(zip(reads, await asyncio.gather(*reads.values()), strict=True))
    job_times: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in found["job_events"]:
        job_times[str(row["job_id"])].append({"at": row["at"]})
    return assemble(
        recent=_recent_rows(
            found["recent_jobs"],
            found["recent_runs"],
            found["recent_sessions"],
            found["recent_dispatch"],
        ),
        command=cmd,
        session_events=found["session_events"],
        job_events=dict(job_times),
        dispatch_steps={
            f"{plan}:{task}": rows for (plan, task), rows in found.get("dispatch_steps", {}).items()
        },
        automation_runs=found["automations"],
        held=found["held"],
        confirmations=found["confirmations"],
        projects=found["projects"],
        plans=found["plans"],
        now=_now(),
        degraded=[name for name in SOURCES if name in failed],
    )
