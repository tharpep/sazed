"""SQL for Claude Code sessions, their steps and open reports (039, 041, 057, 061, 067)."""

from collections.abc import Callable
from datetime import datetime
from typing import Any

from app.activity import live
from app.board.autolink import UNMATCHED_BRANCHES
from app.db import get_pool

STEPS_PER_AGENT = 80
MAIN_STEPS = 1000

_SESSION_COLUMNS = (
    "session_id",
    "host",
    "cwd",
    "repo",
    "branch",
    "card_id",
    "role",
    "started_at",
    "working_since",
    "meta_ts",
    "meta_seq",
    "state",
    "state_ts",
    "state_seq",
    "ended_at",
    "doing",
    "doing_source",
    "doing_ts",
    "doing_seq",
    "question",
    "question_agent",
    "question_ts",
    "question_seq",
    "cleared_ts",
    "cleared_seq",
    "plan",
    "plan_ts",
    "plan_seq",
)

_META = ("host", "cwd", "repo", "branch", "card_id", "role")
_QUESTION_COLUMNS = ("question", "question_agent", "question_ts", "question_seq")


def _newer(pair: str) -> str:
    """The batch's (ts, seq) for `pair` is newer than the stored one; a NULL stored pair loses."""
    return (
        f"(EXCLUDED.{pair}_ts, EXCLUDED.{pair}_seq)"
        f" > (COALESCE(s.{pair}_ts, -1), COALESCE(s.{pair}_seq, -1))"
    )


def _take(columns: tuple[str, ...], pair: str) -> list[str]:
    return [f"{c} = CASE WHEN {_newer(pair)} THEN EXCLUDED.{c} ELSE s.{c} END" for c in columns]


# Identity columns: a newer batch replaces them, an older one only fills what is still missing.
_META_SET = [
    f"{c} = CASE WHEN (EXCLUDED.meta_ts, EXCLUDED.meta_seq) >= (s.meta_ts, s.meta_seq)"
    f" THEN COALESCE(EXCLUDED.{c}, s.{c}) ELSE COALESCE(s.{c}, EXCLUDED.{c}) END"
    for c in _META
]

# Every SET expression reads the old row, so the pair columns can be assigned in any order.
_UPSERT = f"""
    INSERT INTO agent_sessions AS s ({", ".join(_SESSION_COLUMNS)})
    VALUES ({", ".join(f"${n}" for n in range(1, len(_SESSION_COLUMNS) + 1))})
    ON CONFLICT (session_id) DO UPDATE SET
        {", ".join(_META_SET)},
        {", ".join(_take(("meta_ts", "meta_seq"), "meta"))},
        started_at = LEAST(s.started_at, EXCLUDED.started_at),
        working_since = COALESCE(EXCLUDED.working_since, s.working_since),
        last_heard_at = NOW(),
        {", ".join(_take(("state", "ended_at", "state_ts", "state_seq"), "state"))},
        {", ".join(_take(("doing", "doing_source", "doing_ts", "doing_seq"), "doing"))},
        {", ".join(_take(_QUESTION_COLUMNS, "question"))},
        {", ".join(_take(("cleared_ts", "cleared_seq"), "cleared"))},
        {", ".join(_take(("plan", "plan_ts", "plan_seq"), "plan"))}
"""

_STORED = """
    SELECT session_id, question_agent, question_ts, question_seq, state_ts, state_seq,
           working_since, plan, plan_ts, plan_seq
    FROM agent_sessions
    WHERE session_id = ANY($1::text[])
    ORDER BY session_id
    FOR UPDATE
"""

_INSERT_EVENTS = """
    INSERT INTO agent_session_events
        (session_id, agent_id, agent_type, ts, seq, kind, tool, target, text, error)
    SELECT * FROM unnest($1::text[], $2::text[], $3::text[], $4::float8[], $5::int[],
                         $6::text[], $7::text[], $8::text[], $9::text[], $10::bool[])
    ON CONFLICT (session_id, agent_id, ts, seq) DO NOTHING
    RETURNING session_id, agent_id
"""

_EVENT_COLUMNS = (
    "session_id",
    "agent_id",
    "agent_type",
    "ts",
    "seq",
    "kind",
    "tool",
    "target",
    "text",
    "error",
)

_PRUNE = """
    DELETE FROM agent_session_events WHERE id IN (
        SELECT id FROM agent_session_events
        WHERE session_id = $1 AND agent_id = $2
        ORDER BY ts DESC, seq DESC
        OFFSET $3)
"""


async def ingest(
    build: Callable[[dict[str, dict[str, Any]]], list[dict[str, Any]]],
    events: list[dict[str, Any]],
) -> int:
    """Lock each session's row, build its upsert from what is stored, insert the new events, prune
    every agent they touched and announce the sessions. Returns how many events were new."""
    async with get_pool().acquire() as conn, conn.transaction():
        ids = sorted({e["session_id"] for e in events})
        stored = {r["session_id"]: dict(r) for r in await conn.fetch(_STORED, ids)}
        # Lock and insert rows in one fixed order, so two batches over the same new sessions in
        # opposite orders cannot deadlock.
        sessions = sorted(build(stored), key=lambda s: s["session_id"])
        await conn.executemany(_UPSERT, [tuple(s[c] for c in _SESSION_COLUMNS) for s in sessions])
        steps = [e for e in events if e["kind"] != "plan"]
        columns = [[e[c] for e in steps] for c in _EVENT_COLUMNS]
        inserted = await conn.fetch(_INSERT_EVENTS, *columns)
        touched = {(r["session_id"], r["agent_id"]) for r in inserted}
        if touched:
            await conn.executemany(
                _PRUNE,
                [
                    (sid, agent, STEPS_PER_AGENT if agent else MAIN_STEPS)
                    for sid, agent in sorted(touched)
                ],
            )
        await live.notify_sessions(conn, ids)
    return len(inserted)


async def trails(session_ids: list[str]) -> list[dict[str, Any]]:
    """The kept main-thread tool calls, one row per run of one tool, oldest first."""
    rows = await get_pool().fetch(
        """
        SELECT session_id, tool, COUNT(*)::int AS count,
               COUNT(*) FILTER (WHERE error)::int AS failed
        FROM (
            SELECT session_id, tool, error,
                   row_number() OVER (PARTITION BY session_id ORDER BY ts, seq) AS n,
                   row_number() OVER (PARTITION BY session_id, tool ORDER BY ts, seq) AS k
            FROM agent_session_events
            WHERE session_id = ANY($1::text[]) AND agent_id = '' AND kind = 'tool'
        ) calls
        GROUP BY session_id, tool, n - k
        ORDER BY session_id, MIN(n)
        """,
        session_ids,
    )
    return [dict(r) for r in rows]


async def recent(hours: int) -> list[dict[str, Any]]:
    rows = await get_pool().fetch(
        """
        SELECT * FROM agent_sessions
        WHERE last_heard_at > NOW() - make_interval(hours => $1)
        ORDER BY last_heard_at DESC
        """,
        hours,
    )
    return [dict(r) for r in rows]


async def get(session_id: str) -> dict[str, Any] | None:
    row = await get_pool().fetchrow(
        "SELECT * FROM agent_sessions WHERE session_id = $1", session_id
    )
    return dict(row) if row else None


async def events(session_id: str) -> list[dict[str, Any]]:
    rows = await get_pool().fetch(
        """
        SELECT agent_id, agent_type, ts, seq, kind, tool, target, text, error
        FROM agent_session_events WHERE session_id = $1
        ORDER BY ts, seq
        """,
        session_id,
    )
    return [dict(r) for r in rows]


async def events_since(session_ids: list[str], since: float) -> list[dict[str, Any]]:
    """The (session_id, ts) of each step these sessions logged since `since`, epoch seconds."""
    rows = await get_pool().fetch(
        "SELECT session_id, ts FROM agent_session_events"
        " WHERE session_id = ANY($1::text[]) AND ts >= $2",
        session_ids,
        since,
    )
    return [dict(r) for r in rows]


async def ended_since(hours: int) -> list[dict[str, Any]]:
    """Each session that ended in the last `hours`, newest first, with its card and that card's
    title: the one it names, else the only open card on its branch, else the only card there."""
    rows = await get_pool().fetch(
        """
        SELECT a.session_id, a.repo, a.branch, a.ended_at,
               COALESCE(named.id, matched.id::uuid) AS card_id,
               COALESCE(named.title, matched.title) AS card_title,
               CASE WHEN named.id IS NULL THEN matched.short
                    WHEN named.short_for = named.title THEN named.short END AS card_short
        FROM agent_sessions a
        LEFT JOIN backlog_items named ON named.id = a.card_id
        LEFT JOIN LATERAL (
            SELECT CASE WHEN COUNT(*) FILTER (WHERE b.open) = 1
                        THEN MIN(b.id::text) FILTER (WHERE b.open)
                        WHEN COUNT(*) = 1 THEN MIN(b.id::text) END AS id,
                   CASE WHEN COUNT(*) FILTER (WHERE b.open) = 1
                        THEN MIN(b.title) FILTER (WHERE b.open)
                        WHEN COUNT(*) = 1 THEN MIN(b.title) END AS title,
                   CASE WHEN COUNT(*) FILTER (WHERE b.open) = 1
                        THEN MIN(b.short) FILTER (WHERE b.open)
                        WHEN COUNT(*) = 1 THEN MIN(b.short) END AS short
            FROM (SELECT id, title, session_branch,
                         CASE WHEN short_for = title THEN short END AS short,
                         status NOT IN ('done', 'dismissed', 'stale', 'parked') AS open
                  FROM backlog_items) b
            WHERE a.card_id IS NULL AND b.session_branch = a.branch AND a.branch <> ALL($2::text[])
        ) matched ON TRUE
        WHERE a.ended_at > NOW() - make_interval(hours => $1)
        ORDER BY a.ended_at DESC
        """,
        hours,
        sorted(UNMATCHED_BRANCHES),
    )
    return [dict(r) for r in rows]


async def open_reports(hours: int) -> list[dict[str, Any]]:
    """Each session a computer listed or closed in the last `hours`, with that computer."""
    rows = await get_pool().fetch(
        """
        SELECT o.session_id, o.device_id, o.name, o.status, o.waiting_for, o.started_at, o.since,
               o.heard_at, o.open, o.closed_at, d.name AS device_name,
               d.sessions_at AS device_heard_at
        FROM open_sessions o
        JOIN devices d ON d.id = o.device_id
        WHERE COALESCE(o.closed_at, o.heard_at) > NOW() - make_interval(hours => $1, mins => 2)
        ORDER BY o.heard_at DESC, o.session_id
        """,
        hours,
    )
    return [dict(r) for r in rows]


async def helpers(session_ids: list[str], since: float) -> list[dict[str, Any]]:
    """Each subagent heard since `since`: its newest start and stop, newest and oldest kept ts."""
    rows = await get_pool().fetch(
        """
        SELECT session_id, agent_id,
               (array_agg(agent_type ORDER BY ts DESC, seq DESC)
                   FILTER (WHERE agent_type IS NOT NULL))[1] AS agent_type,
               MAX(ts) FILTER (WHERE kind = 'agent_start') AS started_ts,
               MAX(ts) FILTER (WHERE kind = 'agent_stop') AS stopped_ts,
               MAX(ts) AS last_ts,
               MIN(ts) AS first_ts
        FROM agent_session_events
        WHERE session_id = ANY($1::text[]) AND agent_id <> ''
        GROUP BY session_id, agent_id
        HAVING MAX(ts) >= $2
        """,
        session_ids,
        since,
    )
    return [dict(r) for r in rows]


async def computers(hours: int) -> list[dict[str, Any]]:
    """The approved devices that listed their sessions in the last `hours`, newest first."""
    rows = await get_pool().fetch(
        """
        SELECT name, sessions_at AS heard_at FROM devices
        WHERE approved_at IS NOT NULL AND sessions_at > NOW() - make_interval(hours => $1)
        ORDER BY sessions_at DESC
        """,
        hours,
    )
    return [dict(r) for r in rows]


async def last_heard_at() -> datetime | None:
    return await get_pool().fetchval("SELECT MAX(last_heard_at) FROM agent_sessions")


async def projects_by_workstream() -> dict[str, dict[str, str]]:
    rows = await get_pool().fetch(
        "SELECT w.id, p.slug, p.title FROM workstreams w JOIN projects p ON p.id = w.project_id"
    )
    return {str(r["id"]): {"slug": r["slug"], "title": r["title"]} for r in rows}
