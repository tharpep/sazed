"""GET /board/live: the payload the console's live board panel polls."""

import asyncio
import math
import uuid
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from app.automations import store as automations
from app.board import command, plans, projects
from app.jobs import store as jobs
from app.record import store as record
from app.sessions import store as sessions

PULSE_BUCKETS = 12
PULSE_WIDTH_S = 25
MAPS_SHOWN = 6
TITLE_CHARS = 200
JOB_EVENTS_READ = 500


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


def _running(
    cmd: dict[str, Any],
    session_events: list[dict[str, Any]],
    job_events: dict[str, list[dict[str, Any]]],
    automation_runs: list[dict[str, Any]],
    now: datetime,
) -> list[dict[str, Any]]:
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
        started = datetime.fromtimestamp(now.timestamp() - w["elapsed_s"], UTC)
        if w["kind"] == "job":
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
            units.append(
                _unit(
                    "dispatch",
                    f"{w['plan']}:{w['task']}",
                    w["title"],
                    now,
                    doing=w["line"] or (w["steps"][0] if w["steps"] else None),
                    started=started,
                    last=w["heartbeat_at"] or started,
                )
            )
    for r in automation_runs:
        units.append(
            _unit("automation", r["id"], r["name"], now, started=r["started_at"], last=now)
        )
    units.sort(key=lambda pair: (pair[1]["quiet"], -pair[0].timestamp()))
    return [unit for _, unit in units]


def _project(row: dict[str, Any]) -> dict[str, Any]:
    steps = row["workstreams"]
    current = next((w for w in steps if w["status"] == "in_flight"), None) or next(
        (w for w in steps if w["status"] == "next"), None
    )
    if current is None:
        state, step = "quiet", None
    else:
        progress = current["progress"]
        state = "running" if progress["in_flight"] else "ready" if progress["next"] else "quiet"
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
    automation_runs: list[dict[str, Any]],
    held: list[dict[str, Any]],
    confirmations: int,
    projects: list[dict[str, Any]],
    plans: list[dict[str, Any]],
    now: datetime,
) -> dict[str, Any]:
    return {
        "now": now.isoformat(),
        "needs_you": _needs(command, held, confirmations),
        "running": _running(command, session_events, job_events, automation_runs, now),
        "projects": [_project(p) for p in projects if p["tier"] == "active"],
        "maps": _maps(plans),
    }


async def summary() -> dict[str, Any]:
    now = datetime.now(UTC)
    cmd = await command.summary()
    live_sessions = [s["session_id"] for s in cmd["sessions"] if s["state"] != "ended"]
    job_ids = [w["job_id"] for w in cmd["working"] if w["kind"] == "job"]
    since = now.timestamp() - PULSE_BUCKETS * PULSE_WIDTH_S
    events, runs, held, confirmations, project_rows, plan_rows, *per_job = await asyncio.gather(
        sessions.events_since(live_sessions, since),
        automations.running_runs(),
        record.pending_held(),
        record.confirmations_pending(),
        projects.list_projects(),
        plans.list_plans(state="active"),
        *(jobs.get_recent_events(uuid.UUID(j), JOB_EVENTS_READ) for j in job_ids),
    )
    return assemble(
        command=cmd,
        session_events=events,
        job_events=dict(zip(job_ids, per_job, strict=True)),
        automation_runs=runs,
        held=held,
        confirmations=confirmations,
        projects=project_rows,
        plans=plan_rows,
        now=now,
    )
