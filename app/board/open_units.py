"""The live board's `open` rows: a computer's report decides while current, else the hooks."""

import math
from collections import defaultdict
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

from app.board import names
from app.sessions import service as sessions

PULSE_BUCKETS = 12
PULSE_WIDTH_S = 25
TITLE_CHARS = 200
REPORT_SLACK = timedelta(seconds=60)
HELPER_QUIET_S = 30 * 60
STATES = ("needs_you", "working", "your_turn")
REPORTED_STATES = {"waiting": "needs_you", "busy": "working", "idle": "your_turn"}
WANTS_OK = "Wants your OK to go on"
ASKS_SOMETHING = "Asks you something"
WAITING_ASKS = {
    "permission prompt": WANTS_OK,
    "sandbox request": WANTS_OK,
    "worker request": WANTS_OK,
    "input needed": ASKS_SOMETHING,
    "dialog open": ASKS_SOMETHING,
}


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


def moment(value: float | datetime) -> datetime:
    return value if isinstance(value, datetime) else datetime.fromtimestamp(value, UTC)


def iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def first_line(text: str | None, fallback: str) -> str:
    """The first non-empty line of `text`, cut short."""
    lines = (text or "").strip().splitlines()
    return (lines[0].strip() if lines else fallback)[:TITLE_CHARS] or fallback


def session_name(repo: str | None, branch: str | None) -> str:
    return f"{repo or ''} {branch or ''}".strip()


def _open_card(view: dict[str, Any]) -> dict[str, Any] | None:
    return view["card"] if view["card"] and view["card"]["stage"] != "done" else None


def _card_short(name: str | None, view: dict[str, Any] | None) -> dict[str, str]:
    """`short` for a session row, only when its card's title is what titles it."""
    return {} if name or view is None else names.ref_short(_open_card(view))


def _card_ref(name: str | None, view: dict[str, Any] | None) -> dict[str, str]:
    """`card` for a finished session row, only when a card is what titles it."""
    card = None if name or view is None else _open_card(view)
    kind, _, raw_id = (card or {}).get("id", "").partition(":")
    return {"card": raw_id} if kind == "item" else {}


def session_title(name: str | None, view: dict[str, Any] | None) -> str | None:
    """The reported name, else the open card's title, else repo and branch; None with none."""
    if name or view is None:
        return name or None
    card = _open_card(view)
    return card["title"] if card else session_name(view["repo"], view["branch"]) or None


def work_units(
    command: dict[str, Any],
    job_events: dict[str, list[dict[str, Any]]],
    dispatch_steps: dict[str, list[dict[str, Any]]],
    automation_runs: list[dict[str, Any]],
    now: datetime,
    failed: frozenset[str],
) -> Iterator[dict[str, Any]]:
    """Each working job, dispatch task and automation run, as both live board lists read it."""
    for w in command["working"]:
        if w["kind"] == "job":
            started = datetime.fromtimestamp(now.timestamp() - w["elapsed_s"], UTC)
            times = [e["at"] for e in job_events.get(w["job_id"], [])]
            last = max(times, default=started)
            yield {
                "kind": "job",
                "id": w["job_id"],
                "title": w["title"],
                "doing": w["steps"][0] if w["steps"] else None,
                "status": w["status"],
                "started": started,
                "last": last,
                "last_step": last,
                "pulse": pulse(times, now),
                "has_activity_data": "job_events" not in failed,
            }
        else:
            unit_id = f"{w['plan']}:{w['task']}"
            started = moment(w["running_since"])
            times = [s["ts"] for s in dispatch_steps.get(unit_id, [])]
            yield {
                "kind": "dispatch",
                "id": unit_id,
                "title": w["title"],
                "doing": w["line"] or (w["steps"][0] if w["steps"] else None),
                "status": "running",
                "started": started,
                "last": max(map(moment, times), default=w["heartbeat_at"] or started),
                "last_step": max(map(moment, times), default=w["heartbeat_at"]),
                "pulse": pulse(times, now),
                "has_activity_data": "dispatch_steps" not in failed,
            }
    for r in automation_runs:
        yield {
            "kind": "automation",
            "id": r["id"],
            "title": r["name"],
            "doing": None,
            "status": "running",
            "started": r["started_at"],
            "last": r["started_at"],
            "last_step": None,
            "pulse": [0] * PULSE_BUCKETS,
            "has_activity_data": False,
        }


def _going(helpers: list[dict[str, Any]], now: datetime) -> dict[str, list[dict[str, Any]]]:
    """Each session's subagents still at work, the longest going first."""
    cutoff = now.timestamp() - HELPER_QUIET_S
    found: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for h in helpers:
        if h["last_ts"] >= cutoff and not sessions.finished(h["started_ts"], h["stopped_ts"]):
            since = moment(h["first_ts"] if h["started_ts"] is None else h["started_ts"])
            found[h["session_id"]].append({"name": h["agent_type"] or "helper", "since": since})
    for going in found.values():
        going.sort(key=lambda h: h["since"])
    return found


def _ended(report: dict[str, Any], ended_at: datetime | None) -> bool:
    """Whether the hooks' end closes this report, which a computer may list just after it."""
    return ended_at is not None and report["heard_at"] <= ended_at + REPORT_SLACK


def _source(
    report: dict[str, Any] | None,
    view: dict[str, Any] | None,
    ended_at: datetime | None,
    now: datetime,
) -> str | None:
    """Whose word holds for a session, "report" or "hooks"; None when it is closed."""
    hooked = view is not None and view["state"] != "ended"
    if report is None:
        return "hooks" if hooked else None
    if _ended(report, ended_at):
        return None
    seen_at = report["device_heard_at" if report["open"] else "closed_at"]
    ahead = view is not None and view["last_heard_at"] > seen_at + REPORT_SLACK
    if report["open"] and (now - report["device_heard_at"] <= REPORT_SLACK or not ahead):
        return "report"
    return "hooks" if ahead and hooked else None


def _doing(view: dict[str, Any] | None) -> str | None:
    text = view["doing"] if view else None
    if not text:
        return None
    if view["doing_source"] == "task":
        return text[0].upper() + text[1:]
    return f"Last commit on {text}" if view["doing_source"] == "commit" else text


def _session_row(
    session_id: str,
    report: dict[str, Any] | None,
    view: dict[str, Any] | None,
    by_report: bool,
    helpers: list[dict[str, Any]],
    steps: list[float],
    now: datetime,
    failed: frozenset[str],
) -> dict[str, Any]:
    question = view["question"] if view else None
    if by_report:
        state = REPORTED_STATES[report["status"]]
    elif question:
        state = "needs_you"
    else:
        state = "your_turn" if view["status"] == "idle" else "working"

    if state == "your_turn" and helpers:
        state, since = "working", helpers[0]["since"]
    elif by_report and report["since"]:
        since = report["since"]
    elif state == "needs_you":
        since = question["asked_at"] if question else None
    elif view is None:
        since = report["started_at"]
    else:
        since = view["working_since" if state == "working" else "last_heard_at"]

    asks = None
    if state == "needs_you":
        asked = first_line(question["text"], "") if question else ""
        asks = asked or (WAITING_ASKS.get(report["waiting_for"]) if by_report else None)

    no_pulse = state == "your_turn" or view is None or "session_events" in failed
    name = report and report["name"]
    return _card_short(name, view) | {
        "kind": "session",
        "id": session_id,
        "title": session_title(name, view) or "New session",
        "state": state,
        "since": since,
        "doing": _doing(view),
        "asks": asks,
        "last_step_at": iso(view["last_heard_at"]) if view else None,
        "helpers": [{"name": h["name"], "since": iso(h["since"])} for h in helpers],
        "pulse": None if no_pulse else pulse(steps, now),
        "computer": report["device_name"] if by_report else None,
        "project": ((view or {}).get("project") or {}).get("slug"),
    }


def _rank(row: dict[str, Any]) -> tuple[int, bool, float]:
    since = row["since"]
    return STATES.index(row["state"]), since is None, -since.timestamp() if since else 0.0


def build(
    *,
    command: dict[str, Any],
    reports: list[dict[str, Any]],
    helpers: list[dict[str, Any]],
    session_events: list[dict[str, Any]],
    job_events: dict[str, list[dict[str, Any]]],
    dispatch_steps: dict[str, list[dict[str, Any]]],
    automation_runs: list[dict[str, Any]],
    now: datetime,
    failed: frozenset[str],
    ended: dict[str, datetime] | None = None,
    job_last: dict[str, datetime | None] | None = None,
    job_projects: dict[str, str | None] | None = None,
    plans: dict[str, Any] | None = None,
    trails: dict[str, list[list[Any]]] | None = None,
) -> list[dict[str, Any]]:
    """The `open` rows by state; `job_last` is each job's newest event, None when unreadable."""
    views = {s["session_id"]: s for s in command["sessions"]}
    reported = {r["session_id"]: r for r in reports}
    going = _going(helpers, now)
    steps: dict[str, list[float]] = defaultdict(list)
    for e in session_events:
        steps[e["session_id"]].append(e["ts"])

    rows = []
    for session_id in {**views, **reported}:
        report, view = reported.get(session_id), views.get(session_id)
        if view and view["state"] == "ended":
            ended_at = view["ended_at"]
        else:
            ended_at = (ended or {}).get(session_id)
        if source := _source(report, view, ended_at, now):
            rows.append(
                _session_row(
                    session_id,
                    report,
                    view,
                    source == "report",
                    going.get(session_id, []),
                    steps.get(session_id, []),
                    now,
                    failed,
                )
                | {
                    "plan": sessions.unfinished_plan((plans or {}).get(session_id)),
                    "trail": (trails or {}).get(session_id) or None,
                }
            )
    for w in work_units(command, job_events, dispatch_steps, automation_runs, now, failed):
        last = w["last_step"]
        if w["kind"] == "job" and job_last is not None:
            last = job_last.get(w["id"], w["started"])
        rows.append(
            {
                "kind": w["kind"],
                "id": w["id"],
                "title": w["title"],
                "state": "working",
                "since": w["started"],
                "doing": w["doing"],
                "asks": None,
                "last_step_at": iso(last),
                "helpers": [],
                "pulse": w["pulse"] if w["has_activity_data"] else None,
                "computer": None,
                "project": (job_projects or {}).get(w["id"]),
                "plan": None,
                "trail": ((trails or {}).get(w["id"]) or None) if w["kind"] == "job" else None,
            }
        )
    rows.sort(key=_rank)
    return [{**row, "since": iso(row["since"])} for row in rows]


def recent(
    rows: list[dict[str, Any]],
    *,
    command: dict[str, Any],
    reports: list[dict[str, Any]],
    ended: dict[str, datetime],
    listed: set[str],
) -> list[dict[str, Any]]:
    """The finished rows plus closed reports, minus `listed`, titled by the reported name."""
    views = {s["session_id"]: s for s in command["sessions"]}
    reported = {r["session_id"]: r for r in reports}
    kept = []
    for row in rows:
        if row["kind"] == "session":
            if row["id"] in listed:
                continue
            report = reported.get(row["id"])
            if report and report["name"]:
                row = {**row, "title": report["name"]}
                row.pop("short", None)
                row.pop("card", None)
        kept.append(row)
    held = {row["id"] for row in kept if row["kind"] == "session"}
    for session_id, report in reported.items():
        if session_id in listed or session_id in held:
            continue
        ended_at = ended.get(session_id)
        if report["open"] and not _ended(report, ended_at):
            continue
        view = views.get(session_id)
        if title := session_title(report["name"], view):
            kept.append(
                _card_short(report["name"], view)
                | _card_ref(report["name"], view)
                | {
                    "kind": "session",
                    "id": session_id,
                    "title": title,
                    "outcome": "done",
                    "finished_at": ended_at or report["heard_at"],
                    "project": None,
                }
            )
    return kept
