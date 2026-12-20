"""GET /board/live: the payload the console's live board panel polls."""

import asyncio
import logging
import math
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Iterable
from datetime import UTC, datetime
from typing import Any, TypeVar

from app.automations import store as automations
from app.board import command, dispatch, plans, projects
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
)
PULSE_BUCKETS = 12
PULSE_WIDTH_S = 25
MAPS_SHOWN = 6
TITLE_CHARS = 200


def pulse(
    timestamps: Iterable[float | datetime],
    now: datetime,
    buckets: int = PULSE_BUCKETS,
    width_s: float = PULSE_WIDTH_S,
) -> list[int]:
    """Timestamps counted into `buckets` windows of `width_s` seconds ending at `now`."""
    counts = [0] * buckets
    end = now.timestamp()
    for ts in timestamps:
        age = end - (ts.timestamp() if isinstance(ts, datetime) else ts)
        if 0 <= age < buckets * width_s:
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
    found: list[tuple[datetime, dict[str, Any]]] = []

    def add(kind, title, source, since, ref):
        found.append(
            (since, {"kind": kind, "title": title, "source": source, "since": None, "ref": ref})
        )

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
            add("card", n["next"], n["title"], n["updated_at"], {"card_id": n["id"]})
    for c in cmd["plans_to_approve"]:
        ref = {"card_id": c["id"], "plan_id": c["plan_id"]}
        add("plan", c["title"], c["repo"] or "plan", c["updated_at"], ref)
    found.sort(key=lambda pair: pair[0])
    entries = [{**entry, "since": _iso(since)} for since, entry in found]
    if confirmations > 0:
        entries.append(
            {
                "kind": "confirmations",
                "title": f"{confirmations} confirmations wait in chat",
                "source": "Chat",
                "since": None,
                "ref": {},
            }
        )
    return entries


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
) -> list[dict[str, Any]]:
    """The running units, latest activity first; a job's pulse comes in bursts as its worker posts
    events in batches about every 20 s."""
    by_session: dict[str, list[float]] = defaultdict(list)
    for e in session_events:
        by_session[e["session_id"]].append(e["ts"])
    units = []
    for s in cmd["sessions"]:
        if s["state"] == "ended":
            continue
        card = s["card"]
        units.append(
            _unit(
                "session",
                s["session_id"],
                card["title"] if card else f"{s['repo'] or 'session'} {s['branch'] or ''}".strip(),
                now,
                project=(s["project"] or {}).get("slug"),
                doing=s["doing"],
                started=s["started_at"],
                last=s["last_heard_at"],
                quiet=s["status"] == "not_heard_from",
                status=s["status"],
                pulse=pulse(by_session[s["session_id"]], now),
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
                )
            )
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
                )
            )
    for r in automation_runs:
        units.append(
            _unit(
                "automation", r["id"], r["name"], now, started=r["started_at"], last=r["started_at"]
            )
        )
    units.sort(key=lambda pair: (pair[1]["quiet"], -pair[0].timestamp()))
    return [unit for _, unit in units]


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
) -> dict[str, Any]:
    return {
        "now": now.isoformat(),
        "needs_you": _needs(command, held, confirmations),
        "running": _running(
            command, session_events, job_events, dispatch_steps, automation_runs, now
        ),
        "projects": [_project(p) for p in projects if p["tier"] == "active"],
        "maps": _maps(plans),
        "degraded": degraded or [],
    }


async def _read(source: str, read: Awaitable[T], empty: T, failed: set[str]) -> T:
    """What `read` returns, or `empty` once it fails, with the failure logged and recorded."""
    try:
        return await read
    except Exception:
        logger.warning(
            "live board source %s failed; its part of the panel is empty", source, exc_info=True
        )
        failed.add(source)
        return empty


async def summary() -> dict[str, Any]:
    failed: set[str] = set()
    cmd = await _read(
        "command",
        command.summary(),
        {"needs": [], "working": [], "sessions": [], "plans_to_approve": []},
        failed,
    )
    live_sessions = [s["session_id"] for s in cmd["sessions"] if s["state"] != "ended"]
    job_ids = [uuid.UUID(w["job_id"]) for w in cmd["working"] if w["kind"] == "job"]
    starts = {
        (w["plan"], w["task"]): w["running_since"]
        for w in cmd["working"]
        if w["kind"] == "dispatch"
    }
    since = datetime.now(UTC).timestamp() - PULSE_BUCKETS * PULSE_WIDTH_S
    reads: dict[str, Awaitable[Any]] = {
        "session_events": _read(
            "session_events", sessions.events_since(live_sessions, since), [], failed
        ),
        "job_events": _read(
            "job_events",
            jobs.event_times_since(job_ids, datetime.fromtimestamp(since, UTC)),
            [],
            failed,
        ),
        "automations": _read("automations", automations.running_runs(), [], failed),
        "held": _read("held", record.pending_held(), [], failed),
        "confirmations": _read("confirmations", record.confirmations_pending(), 0, failed),
        "projects": _read("projects", projects.list_projects(), [], failed),
        "plans": _read("plans", plans.list_plans(state="active"), [], failed),
    }
    if starts:
        reads["dispatch_steps"] = _read("dispatch_steps", dispatch.steps_since(starts), {}, failed)
    found = dict(zip(reads, await asyncio.gather(*reads.values()), strict=True))
    job_times: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in found["job_events"]:
        job_times[str(row["job_id"])].append({"at": row["at"]})
    return assemble(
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
        now=datetime.now(UTC),
        degraded=[name for name in SOURCES if name in failed],
    )
