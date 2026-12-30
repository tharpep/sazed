"""Plain-dict rows for the live board's `open` tests: a device's report, a hook view, a helper."""

import uuid
from datetime import UTC, datetime, timedelta

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
DEVICE_ID = uuid.UUID("44444444-4444-4444-4444-444444444444")


def ago(seconds: float, now: datetime = NOW) -> datetime:
    return now - timedelta(seconds=seconds)


def ts(seconds: float, now: datetime = NOW) -> float:
    return now.timestamp() - seconds


def report(
    session_id: str = "s1",
    *,
    status: str = "busy",
    name: str | None = "Trail map runner setup",
    waiting_for: str | None = None,
    heard: float = 5,
    device: float | None = None,
    since: float | None = None,
    started: float | None = 7200,
    is_open: bool = True,
    closed: float | None = None,
    now: datetime = NOW,
) -> dict:
    """An `open_reports` row. `heard` and `device` are seconds ago: the last frame that listed the
    session and the computer's last frame, the same unless `device` is given. A closed row's close
    was noticed `closed` seconds ago, `heard` unless given."""
    closed_at = None if is_open else ago(heard if closed is None else closed, now)
    return {
        "session_id": session_id,
        "device_id": DEVICE_ID,
        "name": name,
        "status": status,
        "waiting_for": waiting_for,
        "started_at": None if started is None else ago(started, now),
        "since": None if since is None else ago(since, now),
        "heard_at": ago(heard, now),
        "open": is_open,
        "closed_at": closed_at,
        "device_name": "PC",
        "device_heard_at": ago(heard if device is None else device, now),
    }


def question(text: str = "Merge or squash?", asked: float = 300) -> dict:
    return {"text": text, "agent_id": None, "asked_at": ago(asked)}


def hooks(
    session_id: str = "s1",
    *,
    state: str = "running",
    status: str | None = None,
    heard: float = 10,
    working: float = 600,
    repo: str | None = "trail-map",
    branch: str | None = "feature/runner",
    card: dict | None = None,
    doing: str | None = None,
    source: str | None = None,
    asking: dict | None = None,
    ended: float | None = None,
) -> dict:
    """A `sessions.service.view()` row, as `command["sessions"]` holds it."""
    return {
        "session_id": session_id,
        "role": None,
        "host": "desk",
        "cwd": "/work/trail-map",
        "repo": repo,
        "branch": branch,
        "started_at": ago(working),
        "working_since": ago(working),
        "last_heard_at": ago(heard),
        "ended_at": None if ended is None else ago(ended),
        "state": state,
        "status": status or state,
        "doing": doing,
        "doing_source": source,
        "doing_at": None if doing is None else ago(heard),
        "question": asking,
        "link": {"status": "none", "card_id": None, "candidates": []},
        "card": card,
        "project": None,
        "pr": None,
    }


def helper(
    agent_id: str = "a1",
    *,
    session_id: str = "s1",
    agent_type: str | None = "Explore",
    started: float | None = 300,
    stopped: float | None = None,
    last: float | None = None,
    first: float | None = None,
    now: datetime = NOW,
) -> dict:
    """A `sessions.store.helpers` row, times given as seconds ago. `last` defaults to the newer of
    the start and the stop, `first` to the oldest time given."""
    if last is None:
        last = min(t for t in (started, stopped) if t is not None)
    if first is None:
        first = max(t for t in (started, stopped, last) if t is not None)
    return {
        "session_id": session_id,
        "agent_id": agent_id,
        "agent_type": agent_type,
        "started_ts": None if started is None else ts(started, now),
        "stopped_ts": None if stopped is None else ts(stopped, now),
        "last_ts": ts(last, now),
        "first_ts": ts(first, now),
    }
