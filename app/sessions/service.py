"""Claude Code sessions reporting through hooks (slice 3): ingest, card links and the reads.

Hooks post events; each event updates its session's newest-wins state and lands as a step under
its agent. Links to cards, "not heard from" and the open question are worked out on read, so a
card renamed or a branch relinked never leaves a stale link behind.
"""

import json
import math
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, Field, ValidationError, model_validator

from app.board import names
from app.board.autolink import UNMATCHED_BRANCHES
from app.config import settings
from app.sessions import store

TEXT_MAX = 300
PART_TITLE_MAX = 120
PARTS_MAX = 30

Kind = Literal[
    "start",
    "prompt",
    "tool",
    "agent_start",
    "agent_stop",
    "doing",
    "question",
    "stop",
    "end",
    "plan",
]
DoingSource = Literal["task", "commit", "pr"]
PartStatus = Literal["pending", "in_progress", "completed"]

# Work from any agent means the session is running, even after the main thread's stop (a
# background subagent). Only the main thread's start or stop means it waits on Pryce; a
# subagent finishing changes nothing.
_WORK = {"prompt", "tool", "agent_start", "doing", "question"}
_MAIN_IDLE = {"start", "stop"}
_CLEARS_QUESTION = {"prompt", "tool", "stop", "end"}


def _state(event: "EventIn") -> str | None:
    if event.kind == "end":
        return "ended"
    if event.kind in _WORK:
        return "running"
    if event.kind in _MAIN_IDLE and not event.agent_id:
        return "idle"
    return None


# 2100-01-01. Bounds ts so a millisecond value is rejected alone instead of overflowing datetime.
TS_MAX = 4_102_444_800


def _cut(limit: int | None):
    def cut(value: Any) -> Any:
        # Postgres text cannot hold NUL, and UTF-8 cannot hold a lone surrogate (a JS hook that
        # slices an emoji in half sends one); either would fail the whole batch.
        if not isinstance(value, str):
            return value
        safe = value.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")
        return safe[:limit]

    return BeforeValidator(cut)


Short = Annotated[str | None, _cut(200)]
Line = Annotated[str | None, _cut(TEXT_MAX)]

ROLES = ("orchestrator",)


def _known_role(value: Any) -> str | None:
    # An unknown role is dropped, not rejected: a newer hook must never lose a batch of steps
    # over a role this Sazed does not know yet.
    return value if value in ROLES else None


Role = Annotated[str | None, BeforeValidator(_known_role)]


class PlanPart(BaseModel):
    title: Annotated[str, _cut(PART_TITLE_MAX)]
    status: PartStatus


def _first_parts(value: Any) -> Any:
    return value[:PARTS_MAX] if isinstance(value, list) else value


class EventIn(BaseModel):
    session_id: Annotated[str, _cut(None)] = Field(..., min_length=1, max_length=200)
    ts: float = Field(..., gt=0, lt=TS_MAX)
    seq: int = Field(..., ge=0, le=2_000_000_000)
    kind: Kind
    agent_id: Short = None
    agent_type: Short = None
    tool: Annotated[str | None, _cut(100)] = None
    target: Line = None
    text: Annotated[str, _cut(TEXT_MAX)] = ""
    error: bool = False
    doing_source: DoingSource | None = None
    host: Short = None
    cwd: Line = None
    repo: Short = None
    branch: Short = None
    card_id: str | None = None
    role: Role = None
    plan: Annotated[list[PlanPart] | None, BeforeValidator(_first_parts)] = None

    @model_validator(mode="after")
    def _check(self) -> "EventIn":
        if not math.isfinite(self.ts):
            raise ValueError("ts must be finite")
        if self.kind == "tool" and not self.tool:
            raise ValueError("a tool event needs tool")
        if self.kind == "doing" and not (self.text and self.doing_source):
            raise ValueError("a doing event needs text and doing_source")
        if self.kind in ("agent_start", "agent_stop") and not self.agent_id:
            raise ValueError(f"an {self.kind} event needs agent_id")
        if self.kind == "plan":
            if self.plan is None:
                raise ValueError("a plan event needs plan")
            if not all(part.title.strip() for part in self.plan):
                raise ValueError("a plan part needs a title")
        if self.kind == "prompt":
            # Prompt text never leaves the machine; a hook that sends it anyway is not stored.
            self.text = ""
        if self.card_id is not None:
            self.card_id = str(parse_card_id(self.card_id))
        return self


def parse_card_id(value: str) -> uuid.UUID:
    raw = value.removeprefix("item:")
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise ValueError("card_id must be item:<uuid> or a uuid") from None


def parse_batch(raw: list[Any]) -> tuple[list[EventIn], list[dict[str, Any]]]:
    """Valid events, and one rejection per malformed event; one bad event never sinks the rest."""
    valid, rejected = [], []
    for index, item in enumerate(raw):
        try:
            valid.append(EventIn.model_validate(item))
        except ValidationError as exc:
            reason = "; ".join(
                f"{'.'.join(str(p) for p in e['loc']) or 'event'}: {e['msg']}" for e in exc.errors()
            )
            rejected.append({"index": index, "error": reason})
    return valid, rejected


def _latest(events: list[EventIn]) -> EventIn | None:
    return max(events, key=lambda e: (e.ts, e.seq), default=None)


def _last(events: list[EventIn], field: str) -> Any:
    found = [e for e in events if getattr(e, field) is not None]
    return getattr(_latest(found), field) if found else None


def _asker(
    question: EventIn | None, stored: dict[str, Any] | None
) -> tuple[tuple[float, int], str] | None:
    """The newest question known, the batch's or the stored one, and the agent that asked it."""
    known = []
    if question:
        known.append(((question.ts, question.seq), question.agent_id or ""))
    if stored and stored.get("question_ts") is not None:
        known.append(((stored["question_ts"], stored["question_seq"]), stored["question_agent"]))
    return max(known, default=None)


def _working_since(changes: list[EventIn], stored: dict[str, Any] | None) -> datetime | None:
    """When the current stretch of work began: the first event after more than
    SESSION_RUNNING_SILENT_S without one. A late event from just before it moves it back."""
    gap = settings.session_running_silent_s
    since = stored.get("working_since") if stored else None
    at = (stored["state_ts"], stored["state_seq"]) if stored else (0.0, 0)
    ordered = sorted(changes, key=lambda e: (e.ts, e.seq))
    for e in reversed([e for e in ordered if (e.ts, e.seq) <= at]):
        if since and 0 < since.timestamp() - e.ts <= gap:
            since = datetime.fromtimestamp(e.ts, UTC)
    for e in [e for e in ordered if (e.ts, e.seq) > at]:
        if since is None or e.ts - at[0] > gap:
            since = datetime.fromtimestamp(e.ts, UTC)
        at = (e.ts, e.seq)
    return since


def _parts(stored: str | list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    return json.loads(stored) if isinstance(stored, str) else stored or []


def _folded(parts: list[PlanPart], old: list[dict[str, Any]], ts: float) -> list[dict[str, Any]]:
    """The new parts, each started one keeping the began_at the old plan has for its title."""
    claimed = {
        i: i for i, part in enumerate(parts) if i < len(old) and old[i]["title"] == part.title
    }
    used = set(claimed)
    for i, part in enumerate(parts):
        if i in claimed or part.status == "pending":
            continue
        for j, before in enumerate(old):
            if j not in used and before["title"] == part.title:
                claimed[i] = j
                used.add(j)
                break
    result = []
    for i, part in enumerate(parts):
        began = None
        if part.status != "pending":
            began = old[claimed[i]]["began_at"] if i in claimed else None
            if began is None and part.status == "in_progress":
                began = ts
        result.append({"title": part.title, "status": part.status, "began_at": began})
    return result


def _planned(batch: list[EventIn], stored: dict[str, Any] | None) -> dict[str, Any]:
    """The plan columns after the main thread's plan events newer than the stored one."""
    at, parts = (-1.0, -1), []
    if stored and stored.get("plan_ts") is not None:
        at, parts = (stored["plan_ts"], stored["plan_seq"]), _parts(stored["plan"])
    newest = None
    events = [e for e in batch if e.kind == "plan" and not e.agent_id]
    for e in sorted(events, key=lambda e: (e.ts, e.seq)):
        if (e.ts, e.seq) > at:
            at, parts, newest = (e.ts, e.seq), _folded(e.plan, parts, e.ts), e
    return {
        "plan": json.dumps(parts) if newest else None,
        "plan_ts": newest.ts if newest else None,
        "plan_seq": newest.seq if newest else None,
    }


def plan_view(stored: str | list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    """The stored parts with began_at as an ISO time, or None with no plan."""
    return [
        part
        | {
            "began_at": None
            if part["began_at"] is None
            else datetime.fromtimestamp(part["began_at"], UTC).isoformat()
        }
        for part in _parts(stored)
    ] or None


def unfinished_plan(stored: str | list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    """The plan while a part of it is not completed, else None."""
    parts = plan_view(stored)
    return parts if parts and any(p["status"] != "completed" for p in parts) else None


def reduce(
    events: list[EventIn], stored: dict[str, dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """One session row per session in the batch, holding the batch's newest value of each
    newest-wins column with the (ts, seq) that set it; the upsert keeps whichever is newer.
    `stored` holds each session's stored question, so a clear from the agent that asked it
    counts even when the question came in an earlier batch, its stored stretch of work and
    its stored plan."""
    by_session: dict[str, list[EventIn]] = {}
    for e in events:
        by_session.setdefault(e.session_id, []).append(e)
    rows = []
    for session_id, batch in by_session.items():
        last = _latest(batch)
        changes = [e for e in batch if _state(e)]
        changing = _latest(changes)
        doing = _latest([e for e in batch if e.kind == "doing"])
        question = _latest([e for e in batch if e.kind == "question"])
        asker = _asker(question, (stored or {}).get(session_id))
        # The main thread or the agent that asked can answer; another subagent working on has not.
        clearers = {"", asker[1]} if asker else {""}
        cleared = _latest(
            [e for e in batch if e.kind in _CLEARS_QUESTION and (e.agent_id or "") in clearers]
        )
        # A batch with no state change (a subagent's stop alone) loses to any stored state.
        state = _state(changing) if changing else "running"
        rows.append(
            {
                "session_id": session_id,
                "host": _last(batch, "host"),
                "cwd": _last(batch, "cwd"),
                "repo": _last(batch, "repo"),
                "branch": _last(batch, "branch"),
                "card_id": uuid.UUID(c) if (c := _last(batch, "card_id")) else None,
                "role": _last(batch, "role"),
                "started_at": datetime.fromtimestamp(min(e.ts for e in batch), UTC),
                "working_since": _working_since(changes, (stored or {}).get(session_id)),
                "meta_ts": last.ts,
                "meta_seq": last.seq,
                "state": state,
                "state_ts": changing.ts if changing else 0.0,
                "state_seq": changing.seq if changing else 0,
                "ended_at": (
                    datetime.fromtimestamp(changing.ts, UTC) if state == "ended" else None
                ),
                "doing": doing.text if doing else None,
                "doing_source": doing.doing_source if doing else None,
                "doing_ts": doing.ts if doing else None,
                "doing_seq": doing.seq if doing else None,
                "question": question.text if question else None,
                "question_agent": (question.agent_id or "") if question else None,
                "question_ts": question.ts if question else None,
                "question_seq": question.seq if question else None,
                "cleared_ts": cleared.ts if cleared else None,
                "cleared_seq": cleared.seq if cleared else None,
                **_planned(batch, (stored or {}).get(session_id)),
            }
        )
    return rows


def event_rows(events: list[EventIn]) -> list[dict[str, Any]]:
    return [
        {
            "session_id": e.session_id,
            "agent_id": e.agent_id or "",
            "agent_type": e.agent_type,
            "ts": e.ts,
            "seq": e.seq,
            "kind": e.kind,
            "tool": e.tool,
            "target": e.target,
            "text": e.text,
            "error": e.error,
        }
        for e in events
    ]


async def ingest(raw: list[Any]) -> dict[str, Any]:
    valid, rejected = parse_batch(raw)
    if not valid:
        return {"accepted": 0, "stored": 0, "rejected": rejected}
    stored = await store.ingest(lambda rows: reduce(valid, rows), event_rows(valid))
    return {"accepted": len(valid), "stored": stored, "rejected": rejected}


# Reads


def status(session: dict[str, Any], now: datetime) -> str:
    """The reported state, or "not_heard_from" once it has been silent too long: a running session
    past SESSION_RUNNING_SILENT_S, one waiting on Pryce (idle, or running with a question open,
    so quiet by design) past SESSION_IDLE_SILENT_S. Nothing is reaped or invented: the last time
    stays as it was."""
    if session["state"] == "ended":
        return "ended"
    silent = (now - session["last_heard_at"]).total_seconds()
    waiting = session["state"] == "idle" or open_question(session) is not None
    limit = settings.session_idle_silent_s if waiting else settings.session_running_silent_s
    return "not_heard_from" if silent > limit else session["state"]


def open_question(session: dict[str, Any]) -> dict[str, Any] | None:
    """A question stays open until a later prompt, tool, stop or end event from the main thread or
    the agent that asked it."""
    if session["question_ts"] is None or session["state"] == "ended":
        return None
    asked = (session["question_ts"], session["question_seq"])
    cleared = (session["cleared_ts"] or -1, session["cleared_seq"] or -1)
    if asked <= cleared:
        return None
    return {
        "text": session["question"],
        "agent_id": session.get("question_agent") or None,
        "asked_at": datetime.fromtimestamp(session["question_ts"], UTC),
    }


def candidates_from_cards(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The cards a session can link to. A card is open while its stage is not done."""
    return [
        {
            "id": c["id"],
            "branch": (c.get("session_link") or {}).get("branch"),
            "done": c["stage"] == "done",
        }
        for c in cards
        if c["kind"] == "item"
    ]


def link(session: dict[str, Any], candidates: list[dict[str, Any]]) -> dict[str, Any]:
    """An explicit card id wins; else one open card whose session_branch is the session's
    branch. Two or more such cards link nothing, and the candidates say which."""
    if session["card_id"]:
        card_id = f"item:{session['card_id']}"
        if any(c["id"] == card_id for c in candidates):
            return {"status": "card_id", "card_id": card_id, "candidates": []}
        return {"status": "unknown_card", "card_id": None, "candidates": [card_id]}
    branch = session["branch"]
    if not branch or branch in UNMATCHED_BRANCHES:
        return {"status": "none", "card_id": None, "candidates": []}
    matches = [c["id"] for c in candidates if c["branch"] == branch and not c["done"]]
    if len(matches) == 1:
        return {"status": "branch", "card_id": matches[0], "candidates": []}
    if matches:
        return {"status": "ambiguous", "card_id": None, "candidates": sorted(matches)}
    return {"status": "none", "card_id": None, "candidates": []}


def _rank(session: dict[str, Any]) -> tuple:
    return (session["state"] != "ended", session["last_heard_at"])


def sessions_by_card(
    sessions: list[dict[str, Any]], links: dict[str, dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """Each linked card's session: one still open before an ended one, then the latest heard."""
    best: dict[str, dict[str, Any]] = {}
    for s in sessions:
        card_id = links[s["session_id"]]["card_id"]
        if card_id and (card_id not in best or _rank(s) > _rank(best[card_id])):
            best[card_id] = s
    return best


def short_id(session_id: str) -> str:
    return session_id[:8]


def card_fields(session: dict[str, Any] | None, now: datetime) -> dict[str, Any]:
    """What a card's session_link gains from its session."""
    if session is None:
        return {"session_id": None, "last_heard_at": None, "doing": None, "session_status": None}
    return {
        "session_id": session["session_id"],
        "last_heard_at": session["last_heard_at"],
        "doing": session["doing"],
        "session_status": status(session, now),
    }


def view(
    session: dict[str, Any],
    linked: dict[str, Any],
    cards: dict[str, dict[str, Any]],
    projects: dict[str, dict[str, str]],
    now: datetime,
) -> dict[str, Any]:
    card = cards.get(linked["card_id"]) if linked["card_id"] else None
    project = projects.get(card["workstream_id"]) if card and card["workstream_id"] else None
    return {
        "session_id": session["session_id"],
        "role": session.get("role"),
        "host": session["host"],
        "cwd": session["cwd"],
        "repo": session["repo"],
        "branch": session["branch"],
        "started_at": session["started_at"],
        "working_since": session.get("working_since") or session["started_at"],
        "last_heard_at": session["last_heard_at"],
        "ended_at": session["ended_at"],
        "state": session["state"],
        "status": status(session, now),
        "doing": session["doing"],
        "doing_source": session["doing_source"],
        "doing_at": (
            datetime.fromtimestamp(session["doing_ts"], UTC) if session["doing_ts"] else None
        ),
        "question": open_question(session),
        "link": linked,
        "card": (
            {"id": card["id"], "title": card["title"], "stage": card["stage"], "next": card["next"]}
            | names.ref_short(card)
            if card
            else None
        ),
        "project": project,
        "pr": card.get("pr") if card else None,
    }


def _step(e: dict[str, Any]) -> dict[str, Any]:
    return {
        "ts": e["ts"],
        "at": datetime.fromtimestamp(e["ts"], UTC),
        "seq": e["seq"],
        "kind": e["kind"],
        "tool": e["tool"],
        "target": e["target"],
        "text": e["text"],
        "error": e["error"],
    }


def finished(started_ts: float | None, stopped_ts: float | None) -> bool:
    """A subagent is done once it stopped at or after it last started, whatever came after."""
    return stopped_ts is not None and (started_ts is None or stopped_ts >= started_ts)


def _newest_ts(steps: list[dict[str, Any]], kind: str) -> float | None:
    return max((e["ts"] for e in steps if e["kind"] == kind), default=None)


def agents(events: list[dict[str, Any]], session_state: str) -> list[dict[str, Any]]:
    """The main thread first, then subagents as first heard, each with its kept steps in order."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for e in sorted(events, key=lambda e: (e["ts"], e["seq"])):
        groups.setdefault(e["agent_id"], []).append(e)
    order = sorted(groups, key=lambda a: (a != "", groups[a][0]["ts"]))
    result = []
    for agent_id in order:
        steps = groups[agent_id]
        types = [e["agent_type"] for e in steps if e["agent_type"]]
        if agent_id == "":
            state = session_state
        else:
            stopped = finished(_newest_ts(steps, "agent_start"), _newest_ts(steps, "agent_stop"))
            state = "done" if stopped else "running"
        result.append(
            {
                "agent_id": agent_id or None,
                "agent_type": types[-1] if types else ("main" if agent_id == "" else None),
                "state": state,
                "first_at": datetime.fromtimestamp(steps[0]["ts"], UTC),
                "last_at": datetime.fromtimestamp(steps[-1]["ts"], UTC),
                "steps": [_step(e) for e in steps],
            }
        )
    return result


@dataclass
class BoardRead:
    """One board read: the cards, the sessions heard in the live window, and each session's link,
    worked out once against every item card before the done window trims the list."""

    cards: list[dict[str, Any]]
    sessions: list[dict[str, Any]]
    links: dict[str, dict[str, Any]]
    active_plans: set[str] = field(default_factory=set)


def _thresholds() -> dict[str, int]:
    return {
        "silent_after_s": settings.session_running_silent_s,
        "idle_silent_after_s": settings.session_idle_silent_s,
    }


async def list_sessions(read: BoardRead) -> dict[str, Any]:
    now = datetime.now(UTC)
    by_id = {c["id"]: c for c in read.cards}
    projects = await store.projects_by_workstream()
    views = [view(s, read.links[s["session_id"]], by_id, projects, now) for s in read.sessions]
    return {
        "live": [v for v in views if v["state"] != "ended"],
        "recent": [v for v in views if v["state"] == "ended"],
        **_thresholds(),
        "window_hours": settings.session_live_hours,
        "now": now,
    }


async def detail(session_id: str, cards: list[dict[str, Any]]) -> dict[str, Any] | None:
    session = await store.get(session_id)
    if session is None:
        return None
    now = datetime.now(UTC)
    projects = await store.projects_by_workstream()
    linked = link(session, candidates_from_cards(cards))
    found = view(session, linked, {c["id"]: c for c in cards}, projects, now)
    return {
        **found,
        "plan": plan_view(session.get("plan")),
        "agents": agents(await store.events(session_id), session["state"]),
        "steps_per_agent": store.STEPS_PER_AGENT,
        "main_steps": store.MAIN_STEPS,
        **_thresholds(),
        "now": now,
    }


def _building_without_a_session(card: dict[str, Any]) -> bool:
    """A card that says "Being built in a terminal session" (a hand-set link with no job and no
    PR; a session's card_id alone never makes a card doing) whose linked session is neither
    running nor idle."""
    link_ = card.get("session_link") or {}
    return (
        card["kind"] == "item"
        and card["stage"] == "doing"
        and card["job_id"] is None
        and bool(link_)
        and link_.get("pr_number") is None
        and link_.get("session_status") not in ("running", "idle")
    )


async def command_part(read: BoardRead, now: datetime) -> dict[str, Any]:
    """Home's live sessions and the counts behind its quiet line and stale banner."""
    by_id = {c["id"]: c for c in read.cards}
    projects = await store.projects_by_workstream()
    return {
        "sessions": [
            view(s, read.links[s["session_id"]], by_id, projects, now)
            for s in read.sessions
            if s["state"] != "ended"
        ],
        "session_health": {
            **_thresholds(),
            "last_heard_at": await store.last_heard_at(),
            "stale_card_ids": [c["id"] for c in read.cards if _building_without_a_session(c)],
        },
    }
