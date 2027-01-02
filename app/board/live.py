"""GET /board/live: the payload the console's live board panel polls."""

import asyncio
import logging
import uuid
from collections import defaultdict
from collections.abc import Awaitable
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

from app.automations import store as automations
from app.board import command, dispatch, names, open_units, plans, projects, prs, results, waits
from app.board import store as board_store
from app.board.open_units import (
    PULSE_BUCKETS,
    PULSE_WIDTH_S,
    first_line,
    iso,
    moment,
    pulse,
    pulse_boundary,
    session_name,
)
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
    "open_sessions",
    "helpers",
    "trails",
)
MAPS_SHOWN = 6
RECENT_HOURS = 24
RECENT_SHOWN = 8
BLOCKING_NEXT = ("Approve the job", "Answer its question")
READS_AT_ONCE = 4
JOB_OUTCOMES = {"succeeded": "done", "failed": "failed", "timed_out": "timed_out"}
RUN_OUTCOMES = {"success": "done", "error": "failed"}
_NEVER = datetime.min.replace(tzinfo=UTC)


def _now() -> datetime:
    return datetime.now(UTC)


def _source_short(card: dict[str, Any] | None) -> dict[str, str]:
    """`source_short`, for a row whose `source` is the card's title."""
    return {f"source_{key}": value for key, value in names.ref_short(card).items()}


_UNNAMED = {"act": None, "project": None, "part": None, "look": [], "by_hand": False}


def _board(cmd: dict[str, Any], projects: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Every card either read saw, by id, command's winning since it alone carries `question`."""
    needs = {n["id"]: n for n in cmd["needs"] if n["kind"] != "dispatch"}
    plans_to_approve = cmd["plans_to_approve"]
    active = {c["plan_id"] for c in plans_to_approve}
    by_hand = {c["id"]: c for c in getattr(cmd, "by_hand", [])}
    read = by_hand | getattr(projects, "cards", {})
    return read | needs | waits.stamped(plans_to_approve, active)


def _waiting(
    known: dict[str, dict[str, Any]], projects: list[dict[str, Any]]
) -> list[tuple[dict[str, Any], str | None]]:
    """Each wait with its project: the active projects' own, then cards on no project read."""
    found = [(w, p["slug"]) for p in projects if p["tier"] == "active" for w in p.get("waits", [])]
    homed = {w["id"] for p in projects for w in p["workstreams"]}
    loose = [c for c in known.values() if c.get("workstream_id") not in homed]
    moved = getattr(projects, "moved", {})
    listed = waits.listed(loose, [], moved=moved, step_of={}, part_of={})
    return found + [(w, None) for w in listed]


def _needs(
    cmd: dict[str, Any],
    held: list[dict[str, Any]],
    confirmations: int,
    projects: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    found: list[tuple[bool, datetime | None, dict[str, Any]]] = []

    def add(kind, title, source, since, ref, blocking=True, named=None):
        entry = {
            "kind": kind,
            "title": title,
            "source": source,
            "since": None,
            "ref": ref,
            "blocking": blocking,
        }
        found.append((blocking, since, entry | _UNNAMED | (named or {})))

    known = _board(cmd, projects)
    homes = {w["id"]: p["slug"] for p in projects for w in p["workstreams"]}
    parts = {w["card_id"]: w["part"] for p in projects for w in p.get("waits", [])}

    for s in cmd["sessions"]:
        if s["question"] and s["state"] != "ended":
            q = s["question"]
            source = s["repo"] or (s["card"] or {}).get("title") or "session"
            ref = {"session_id": s["session_id"], "agent_id": q["agent_id"]}
            title = first_line(q["text"], "A question")
            card = None if s["repo"] else s["card"]
            named = _source_short(card) | {"project": (s["project"] or {}).get("slug")}
            add("question", title, source, q["asked_at"], ref, named=named)
    for h in held:
        add("held", h["title"], "Held action", h["created_at"], {"approval_id": h["id"]})
    for n in cmd["needs"]:
        if n["kind"] == "dispatch":
            add("dispatch", n["title"], n["repo"] or "dispatch", n["updated_at"], {"id": n["id"]})
        elif n.get("question"):
            ref = {"card_id": n["id"], "job_id": n["job_id"]}
            title = first_line(n["question"], n["title"])
            named = _source_short(n) | {
                "act": "answer",
                "project": homes.get(n.get("workstream_id")),
                "part": parts.get(n["id"]),
            }
            add("job", title, n["title"], n["updated_at"], ref, named=named)
    for w, slug in _waiting(known, projects):
        since = datetime.fromisoformat(w["since"]) if w["since"] else None
        named = {"act": w["kind"], "project": slug, "part": w["part"]}
        named |= {"look": w.get("look", []), "by_hand": w.get("by_hand", False)}
        if w["kind"] == "say":
            add("card", w["text"], w["title"], since, {}, False, named)
            continue
        card, ref = known[w["card_id"]], {"card_id": w["card_id"]}
        if card.get("question"):
            continue
        if w["kind"] == "plan":
            ref["plan_id"] = card["plan_id"]
            named |= names.ref_short(card)
            add("plan", w["title"], card["repo"] or "plan", since, ref, False, named)
        else:
            title = waits.HAND_NAME if w["kind"] == "hand" else card["next"]
            if "not_live" in named["look"]:
                title = "It did not go live"
            named |= _source_short(card)
            add("card", title, w["title"], since, ref, card["next"] in BLOCKING_NEXT, named)
    found.sort(key=lambda item: (not item[0], item[1] is None, item[1] or _NEVER))
    entries = [{**entry, "since": iso(since)} for _, since, entry in found]
    if confirmations > 0:
        entries.append(
            {
                "kind": "confirmations",
                "title": f"{confirmations} confirmations wait in chat",
                "source": "Chat",
                "since": None,
                "ref": {},
                "blocking": False,
                **_UNNAMED,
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
        "has_activity_data": fields.pop("has_activity_data", True),
    }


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
        name = card["title"] if card else session_name(s["repo"], s["branch"])
        seen.append(max([s["last_heard_at"], *map(moment, by_session[s["session_id"]])]))
        last, unit = _unit(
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
        units.append((last, unit | names.ref_short(card)))
    for w in open_units.work_units(cmd, job_events, dispatch_steps, automation_runs, now, failed):
        unit_id, title = w.pop("id"), w.pop("title")
        units.append(_unit(w.pop("kind"), unit_id, title, now, **w))
        seen.append(units[-1][0])
    units.sort(key=lambda pair: (pair[1]["quiet"], -pair[0].timestamp()))
    return [unit for _, unit in units], paused, max(seen, default=None)


def _waiting_parts(
    projects: list[dict[str, Any]], needs: list[dict[str, Any]]
) -> dict[str, list[dict[str, str]]]:
    """Each project's parts that a wait is on, in the order its map has them."""
    on = {(n["project"], n["part"]) for n in needs}
    drawn = getattr(projects, "parts", {})
    return {slug: [p for p in parts if (slug, p["id"]) in on] for slug, parts in drawn.items()}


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
        state = "running" if progress["in_flight"] else "ready" if progress["next"] else "quiet"
        step = {
            "position": current["position"],
            "title": current["title"],
            "done": progress["done"],
            "total": progress["total"],
        }
    if any(w["kind"] in waits.WAITING for w in row.get("waits", [])):
        state = "needs_you"
    return {"slug": row["slug"], "title": row["title"], "state": state, "step": step}


def _maps(plan_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    active = [p for p in plan_rows if p["state"] == "active" and p["has_map"]]
    active.sort(key=lambda p: p["last_saved_at"] or datetime.min.replace(tzinfo=UTC), reverse=True)
    return [
        {"slug": p["slug"], "title": p["title"], "updated_at": iso(p["last_saved_at"])}
        for p in active[:MAPS_SHOWN]
    ]


def _recent(
    rows: list[dict[str, Any]], card_rows: list[dict[str, Any]], now: datetime
) -> list[dict[str, Any]]:
    """The newest rows, with a card's own row only where no shown row carries that card."""
    cutoff = now - timedelta(hours=RECENT_HOURS)
    pool = [r for r in rows if r["finished_at"] >= cutoff]
    while True:
        shown = sorted(pool, key=lambda r: r["finished_at"], reverse=True)[:RECENT_SHOWN]
        carried = {r["card"] for r in shown}
        missing = [c for c in card_rows if c["card"] not in carried and c not in pool]
        if not missing:
            return [{**r, "finished_at": iso(r["finished_at"])} for r in shown]
        pool += missing


def _recent_rows(
    job_rows: list[dict[str, Any]],
    run_rows: list[dict[str, Any]],
    session_rows: list[dict[str, Any]],
    dispatch_rows: list[dict[str, Any]],
    job_links: dict[str, dict[str, str | None]] | None = None,
) -> list[dict[str, Any]]:
    """Each finished unit as a recent row, leaving out outcomes that are not a result and
    sessions with no name."""
    linked = job_links or {}

    def row(kind, unit_id, title, outcome, finished_at, project=None):
        return {
            "kind": kind,
            "id": unit_id,
            "title": title,
            "outcome": outcome,
            "finished_at": finished_at,
            "project": project,
            "card": None,
            "pr": None,
        }

    rows = [
        row("job", str(j["id"]), j["title"], JOB_OUTCOMES[j["status"]], j["finished_at"])
        | linked.get(str(j["id"]), {})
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
        | names.ref_short({"short": e.get("card_short")})
        | {"card": str(e["card_id"]) if e.get("card_id") else None}
        for e in session_rows
        if (name := e["card_title"] or session_name(e["repo"], e["branch"]))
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


def _with_results(
    rows: list[dict[str, Any]],
    written: list[dict[str, Any]],
    card_prs: dict[str, str],
) -> list[dict[str, Any]]:
    """Each row with its card, PR and result."""
    by_card = {w["card"]: w for w in written}
    return [
        row
        | {
            "card": row.get("card"),
            "pr": row.get("pr") or card_prs.get(row.get("card")),
            "result": by_card.get(row.get("card"), {}).get("result"),
        }
        for row in rows
    ]


def _card_rows(written: list[dict[str, Any]], card_prs: dict[str, str]) -> list[dict[str, Any]]:
    """A `recent` row for each card whose result is new."""
    return [
        {
            "kind": "card",
            "id": w["card"],
            "title": w["title"],
            "outcome": "done",
            "finished_at": w["written_at"],
            "project": w["project"],
            "card": w["card"],
            "pr": card_prs.get(w["card"]),
            "result": w["result"],
        }
        | names.ref_short(w)
        for w in written
        if w["fresh"]
    ]


def _pr_url(ref: dict[str, Any] | None) -> str | None:
    return prs.block(ref, None)["url"] if ref else None


async def _job_links(job_ids: list[Any]) -> dict[str, dict[str, str | None]]:
    """Each job's card and PR URL."""
    return {
        str(j["job_id"]): {
            "card": str(j["card_id"]) if j["card_id"] else None,
            "pr": _pr_url(prs.job_ref(j)),
        }
        for j in await board_store.job_cards(job_ids)
    }


async def _card_prs(cards: list[str]) -> dict[str, str]:
    """Each card's PR URL, as the board picks it; a card with none is left out."""
    chains: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in await board_store.card_pr_chains(cards):
        chains[str(row["card_id"])].append(row)
    found = {card: _pr_url(prs.item_ref(chain[0], chain)) for card, chain in chains.items()}
    return {card: url for card, url in found.items() if url}


async def _finished_links(
    job_rows: list[dict[str, Any]],
    session_rows: list[dict[str, Any]],
    cmd: dict[str, Any],
    failed: set[str],
    gate: asyncio.Semaphore,
) -> tuple[dict[str, dict[str, str | None]], list[dict[str, Any]], dict[str, str]]:
    """What `recent` reads about cards: each job's link, the results and each card's PR."""
    job_ids = [j["id"] for j in job_rows if j["status"] in JOB_OUTCOMES]
    job_links = await _read("recent", _job_links(job_ids), {}, failed, gate) if job_ids else {}
    named = {link["card"] for link in job_links.values() if link["card"]}
    named |= {str(e["card_id"]) for e in session_rows if e.get("card_id")}
    for s in cmd["sessions"]:
        kind, _, raw_id = (s["card"] or {}).get("id", "").partition(":")
        if kind == "item":
            named.add(raw_id)
    written = await _read("recent", results.listed(sorted(named), RECENT_HOURS), [], failed, gate)
    cards = sorted(named | {w["card"] for w in written})
    card_prs = await _read("recent", _card_prs(cards), {}, failed, gate) if cards else {}
    return job_links, written, card_prs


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
    reports: list[dict[str, Any]] | None = None,
    helpers: list[dict[str, Any]] | None = None,
    computers: list[dict[str, Any]] | None = None,
    ended: dict[str, datetime] | None = None,
    job_last: dict[str, datetime | None] | None = None,
    trails: dict[str, list[list[Any]]] | None = None,
    written: list[dict[str, Any]] | None = None,
    card_prs: dict[str, str] | None = None,
) -> dict[str, Any]:
    failed = frozenset(degraded or [])
    running, paused, last_event = _running(
        command, session_events, job_events, dispatch_steps, automation_runs, now, failed
    )
    homes = {w["id"]: p["slug"] for p in projects for w in p["workstreams"]}
    job_projects = {
        c["job_id"]: homes.get(c.get("workstream_id"))
        for c in _board(command, projects).values()
        if c.get("job_id")
    } | {
        f"{w['plan']}:{w['task']}": w.get("project")
        for w in command["working"]
        if w["kind"] == "dispatch"
    }
    opened = open_units.build(
        command=command,
        reports=reports or [],
        helpers=helpers or [],
        session_events=session_events,
        job_events=job_events,
        dispatch_steps=dispatch_steps,
        automation_runs=automation_runs,
        now=now,
        failed=failed,
        ended=ended,
        job_last=job_last,
        job_projects=job_projects,
        plans=getattr(command, "session_plans", {}),
        trails=getattr(command, "job_trails", {}) | (trails or {}),
    )
    finished = open_units.recent(
        recent or [],
        command=command,
        reports=reports or [],
        ended=ended or {},
        listed={u["id"] for u in opened if u["kind"] == "session"},
    )
    needs = _needs(command, held, confirmations, projects)
    parts = _waiting_parts(projects, needs)
    return {
        "now": now.isoformat(),
        "pulse_end": datetime.fromtimestamp(pulse_boundary(now), UTC).isoformat(),
        "needs_you": needs,
        "running": running,
        "paused_sessions": paused,
        "recent": _recent(
            _with_results(finished, written or [], card_prs or {}),
            _card_rows(written or [], card_prs or {}),
            now,
        ),
        "last_event_at": iso(last_event),
        "projects": [
            _project(p) | {"parts": parts.get(p["slug"], [])}
            for p in projects
            if p["tier"] == "active"
        ],
        "maps": _maps(plans),
        "degraded": degraded or [],
        "computers": [
            {"name": c["name"], "heard_at": iso(c["heard_at"])}
            for c in sorted(computers or [], key=lambda c: c["heard_at"], reverse=True)
        ],
        "open": opened,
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
    reports = await _read("open_sessions", sessions.open_reports(RECENT_HOURS), [], failed, gate)
    live_sessions = [s["session_id"] for s in cmd["sessions"] if s["state"] != "ended"]
    helped = sorted({*live_sessions, *(r["session_id"] for r in reports)})
    helped_since = _now().timestamp() - open_units.HELPER_QUIET_S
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
        "helpers": _read("helpers", sessions.helpers(helped, helped_since), [], failed, gate),
        "computers": _read("open_sessions", sessions.computers(RECENT_HOURS), [], failed, gate),
        "job_last": _read("job_events", jobs.last_event_times(job_ids), None, failed, gate),
        "automations": _read("automations", automations.running_runs(), [], failed, gate),
        "held": _read("held", record.pending_held(), [], failed, gate),
        "confirmations": _read("confirmations", record.confirmations_pending(), 0, failed, gate),
        "projects": _read("projects", projects.list_projects(with_lines=False), [], failed, gate),
        "plans": _read("plans", plans.list_plans(state="active"), [], failed, gate),
        "recent_jobs": _read("recent", board_store.finished_since(RECENT_HOURS), [], failed, gate),
        "recent_runs": _read("recent", automations.finished_runs(RECENT_HOURS), [], failed, gate),
        "recent_sessions": _read("recent", sessions.ended_since(RECENT_HOURS), [], failed, gate),
        "recent_dispatch": _read("recent", dispatch.finished_since(RECENT_HOURS), [], failed, gate),
    }
    shown = sorted({*live_sessions, *(r["session_id"] for r in reports if r["open"])})
    if shown:
        reads["trails"] = _read("trails", sessions.trails(shown), [], failed, gate)
    if starts:
        reads["dispatch_steps"] = _read(
            "dispatch_steps", dispatch.steps_since(starts), {}, failed, gate
        )
    found = dict(zip(reads, await asyncio.gather(*reads.values()), strict=True))
    job_times: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in found["job_events"]:
        job_times[str(row["job_id"])].append({"at": row["at"]})
    if found["job_last"] is None:
        job_last = {str(job_id): None for job_id in job_ids}
    else:
        job_last = {str(row["job_id"]): row["at"] for row in found["job_last"]}
    trails: dict[str, list[list[Any]]] = defaultdict(list)
    for row in found.get("trails", []):
        trails[row["session_id"]].append([row["tool"], row["count"], row["failed"]])
    job_links, written, card_prs = await _finished_links(
        found["recent_jobs"], found["recent_sessions"], cmd, failed, gate
    )
    return assemble(
        trails=dict(trails),
        job_last=job_last,
        recent=_recent_rows(
            found["recent_jobs"],
            found["recent_runs"],
            found["recent_sessions"],
            found["recent_dispatch"],
            job_links,
        ),
        written=written,
        card_prs=card_prs,
        command=cmd,
        reports=reports,
        helpers=found["helpers"],
        computers=found["computers"],
        ended={e["session_id"]: e["ended_at"] for e in found["recent_sessions"]},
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
