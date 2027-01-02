"""Postgres access for jobs and job_events (migration 004)."""

import json
import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from app.config import settings
from app.db import get_pool
from app.policy import counts_toward_cap
from app.policy.decide import _CAPPED_PREFIXES

_JSON_FIELDS = ("params", "meta", "event")
FINAL_STATUSES = ("succeeded", "failed", "cancelled", "timed_out")
# needs_input: the worker stopped to ask Pryce something (plans/11 phase 1, job controls). Not
# final, since continue_job resumes it, but waiters stop waiting: there's nothing more to wait for.
# paused (plans/10 P1.7): a change job stopped by its timeout, tool cap or a worker restart, its
# work so far on a draft PR; resume_job continues it. Not final either.
SETTLED_STATUSES = (*FINAL_STATUSES, "needs_input", "paused")


# Claim order (plans/10 P1.3, migration 011): lower runs first, then oldest.
PRIORITY_PRYCE = 0  # console, his chats, MCP, backlog Approve
PRIORITY_SAZED = 5  # automations, think runs, CI fix-ups, Sazed on its own
PRIORITY_BACKGROUND = 9  # bake-off arms; later autopilot (plans/10 A1). Never ahead of the rest.

BAKEOFF_PREFIX = "bakeoff:"  # requested_by of a bake-off's arms: bakeoff:<id> (My-AI plans/14)


def claim_priority(requested_by: str) -> int:
    """Jobs Pryce starts go before jobs Sazed starts itself; the same split as the daily cap.
    Bake-off arms go after both, so comparing models never delays real work."""
    if requested_by.startswith(BAKEOFF_PREFIX):
        return PRIORITY_BACKGROUND
    return PRIORITY_SAZED if counts_toward_cap(requested_by) else PRIORITY_PRYCE


def _row(rec) -> dict[str, Any]:
    d = dict(rec)
    for f in _JSON_FIELDS:
        if isinstance(d.get(f), str):
            d[f] = json.loads(d[f])
    return d


async def create_job(
    *,
    kind: str,
    agent: str,
    model: str,
    profile: str,
    title: str,
    prompt: str,
    params: dict[str, Any],
    requested_by: str,
    status: str = "queued",
    parent_id: uuid.UUID | None = None,
    variant: str | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    rec = await (conn or get_pool()).fetchrow(
        """
        INSERT INTO jobs (kind, agent, model, profile, title, prompt, params, status,
                          parent_id, requested_by, priority, variant)
        VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8, $9, $10, $11, $12)
        RETURNING *
        """,
        kind,
        agent,
        model,
        profile,
        title,
        prompt,
        json.dumps(params),
        status,
        parent_id,
        requested_by,
        claim_priority(requested_by),
        variant,
    )
    return _row(rec)


async def get_job(job_id: uuid.UUID) -> dict[str, Any] | None:
    rec = await get_pool().fetchrow("SELECT * FROM jobs WHERE id = $1", job_id)
    return _row(rec) if rec else None


async def by_id_prefix(prefix: str) -> list[dict[str, Any]]:
    """The id and title of up to 20 jobs whose id starts with these hex characters."""
    rows = await get_pool().fetch(
        "SELECT id, title FROM jobs WHERE id::text LIKE $1 ORDER BY created_at LIMIT 20",
        f"{prefix}%",
    )
    return [dict(r) for r in rows]


async def pr_review_open(repo: str, pr_number: int) -> bool:
    """A review of this PR is already waiting or running, so another push doesn't queue a second."""
    found = await get_pool().fetchval(
        """
        SELECT 1 FROM jobs
        WHERE kind = 'code_task' AND profile = 'review'
          AND status <> ALL($3::text[])
          AND params->>'repo' = $1 AND params->>'pr_number' = $2
        LIMIT 1
        """,
        repo,
        str(pr_number),
        list(SETTLED_STATUSES),
    )
    return found is not None


async def list_jobs(status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    rows = await get_pool().fetch(
        """
        SELECT id, kind, agent, model, profile, title, status, requested_by, parent_id,
               created_at, started_at, finished_at, left(result, 300) AS result_preview, error
        FROM jobs
        WHERE ($1::text IS NULL OR status = $1)
        ORDER BY created_at DESC
        LIMIT $2
        """,
        status,
        limit,
    )
    return [_row(r) for r in rows]


async def get_events(job_id: uuid.UUID, limit: int = 500) -> list[dict[str, Any]]:
    rows = await get_pool().fetch(
        "SELECT at, event FROM job_events WHERE job_id = $1 ORDER BY id LIMIT $2",
        job_id,
        limit,
    )
    return [_row(r) for r in rows]


async def get_recent_events(job_id: uuid.UUID, limit: int = 200) -> list[dict[str, Any]]:
    """The latest events, oldest first (for a 'what is it doing' summary of a long job)."""
    rows = await get_pool().fetch(
        "SELECT at, event FROM job_events WHERE job_id = $1 ORDER BY id DESC LIMIT $2",
        job_id,
        limit,
    )
    return [_row(r) for r in reversed(rows)]


async def finished_tool_steps(job_id: uuid.UUID) -> list[dict[str, Any]]:
    """The events of every tool call that ended, for this job and the ones it follows."""
    rows = await get_pool().fetch(
        """
        WITH RECURSIVE line AS (
            SELECT id, parent_id FROM jobs WHERE id = $1
            UNION
            SELECT j.id, j.parent_id FROM jobs j JOIN line ON j.id = line.parent_id
        )
        SELECT e.event FROM job_events e JOIN line ON e.job_id = line.id
        WHERE e.event->'step_update'->>'step_type' = 'tool'
          AND e.event->'step_update'->>'state' = 'DONE'
        ORDER BY e.id
        """,
        job_id,
    )
    return [_row(r)["event"] for r in rows]


async def event_times_since(job_ids: list[uuid.UUID], since: datetime) -> list[Any]:
    """The `(job_id, at)` of every event of these jobs from `since` on, in one query."""
    rows = await get_pool().fetch(
        "SELECT job_id, at FROM job_events WHERE job_id = ANY($1) AND at >= $2",
        job_ids,
        since,
    )
    return list(rows)


async def last_event_times(job_ids: list[uuid.UUID]) -> list[Any]:
    """The `(job_id, at)` of each of these jobs' newest event, however old."""
    rows = await get_pool().fetch(
        "SELECT job_id, MAX(at) AS at FROM job_events WHERE job_id = ANY($1) GROUP BY job_id",
        job_ids,
    )
    return list(rows)


async def count_recent(agent: str) -> int:
    """Capped jobs for this agent in the last 24h, by the same prefixes the policy caps (webhook
    reviews included; the hand-written list here had missed them)."""
    return await get_pool().fetchval(
        """
        SELECT COUNT(*) FROM jobs
        WHERE agent = $1 AND created_at > NOW() - INTERVAL '24 hours'
          AND status NOT IN ('cancelled', 'needs_approval')
          AND requested_by LIKE ANY($2::text[])
        """,
        agent,
        [f"{prefix}%" for prefix in _CAPPED_PREFIXES],
    )


async def count_bakeoff_recent() -> int:
    """Bake-off arms created in the last 24h; they have their own cap (jobs_daily_cap_bakeoff)."""
    return await get_pool().fetchval(
        """
        SELECT COUNT(*) FROM jobs
        WHERE created_at > NOW() - INTERVAL '24 hours'
          AND status NOT IN ('cancelled', 'needs_approval')
          AND requested_by LIKE $1
        """,
        f"{BAKEOFF_PREFIX}%",
    )


async def save_changes(job_id: uuid.UUID, changes: dict[str, str | None]) -> None:
    """A result-only change job's files (path -> base64 content, or None for a deletion), kept
    until a bake-off's winner is promoted to a PR (migration 019)."""
    await get_pool().execute(
        """
        INSERT INTO job_changes (job_id, changes) VALUES ($1, $2::jsonb)
        ON CONFLICT (job_id) DO UPDATE SET changes = EXCLUDED.changes, saved_at = NOW()
        """,
        job_id,
        json.dumps(changes),
    )


async def get_changes(job_id: uuid.UUID) -> dict[str, str | None] | None:
    raw = await get_pool().fetchval("SELECT changes FROM job_changes WHERE job_id = $1", job_id)
    if raw is None:
        return None
    return json.loads(raw) if isinstance(raw, str) else raw


async def bakeoff_arms(bakeoff_id: str) -> list[dict[str, Any]]:
    """One bake-off's arms, oldest first: their run rows, plus the job's params and meta for what
    run_rows doesn't carry (tool calls, the changed files, whether it was promoted)."""
    rows = await get_pool().fetch(
        """
        SELECT r.job_id, r.variant, r.agent, r.model, r.state, r.usage, r.checks,
               r.check_passed, r.created_at, r.started_at, r.finished_at, j.params, j.meta,
               (SELECT count(*) FROM jsonb_object_keys(c.changes)) AS changed_files
        FROM run_rows r
        JOIN jobs j ON j.id::text = r.job_id
        LEFT JOIN job_changes c ON c.job_id = j.id
        WHERE r.shape = 'job' AND r.variant LIKE $1
        ORDER BY r.created_at
        """,
        f"{BAKEOFF_PREFIX}{bakeoff_id}:%",
    )
    out = []
    for r in rows:
        d = _row(r)
        for f in ("usage", "checks"):
            if isinstance(d.get(f), str):
                d[f] = json.loads(d[f])
        out.append(d)
    return out


async def expire_stale(silent_only: bool = False) -> list[dict[str, Any]]:
    """Mark running jobs whose worker went silent (or overran their timeout) as timed_out.
    The reaper passes silent_only: a healthy job can outlast timeout_s plus the grace (repo prep,
    a fix round and a repair round each get a fresh budget), and only an idle worker's claim may
    judge the wall clock. Safe to run concurrently: a second UPDATE re-checks
    status = 'running' after the first commits, so each job is returned to exactly one caller."""
    rows = await get_pool().fetch(
        """
        UPDATE jobs SET status = 'timed_out', finished_at = NOW(),
               error = COALESCE(error, 'worker stopped reporting')
        WHERE status = 'running'
          AND (heartbeat_at < NOW() - make_interval(secs => $1::int)
               OR (NOT $2::boolean AND started_at + make_interval(
                    secs => COALESCE((params->>'timeout_s')::int, 300) + $1::int
                  ) < NOW()))
        RETURNING *
        """,
        settings.job_heartbeat_grace_s,
        silent_only,
    )
    return [_row(r) for r in rows]


# A Claude job that Pryce's plan refused records {"window", "resets_at"} in meta.rate_limited
# (plans/10 P1.2). Until the latest such reset passes, queued Claude jobs wait: they would only
# be refused too. 8 days covers the longest window (seven_day).
_PLAN_LIMIT_UNTIL = """
    SELECT max((r.meta->'rate_limited'->>'resets_at')::double precision)
    FROM jobs r
    WHERE r.agent = 'claude' AND r.finished_at > NOW() - INTERVAL '8 days'
      AND jsonb_typeof(r.meta->'rate_limited'->'resets_at') = 'number'
      AND (r.meta->'rate_limited'->>'resets_at')::double precision > extract(epoch FROM NOW())
"""


async def plan_limit_until() -> float | None:
    """When Pryce's plan accepts Claude jobs again (epoch seconds), or None if it does now."""
    return await get_pool().fetchval(_PLAN_LIMIT_UNTIL)


async def due_rate_limit_resumes() -> list[dict[str, Any]]:
    """Change jobs paused by the plan limit whose reset has passed and that nobody has resumed."""
    rows = await get_pool().fetch(
        """
        SELECT * FROM jobs p
        WHERE p.status = 'paused' AND p.meta->>'pause_reason' = 'rate_limit'
          AND jsonb_typeof(p.meta->'resume_after') = 'number'
          AND (p.meta->>'resume_after')::double precision <= extract(epoch FROM NOW())
          AND NOT EXISTS (SELECT 1 FROM jobs c WHERE c.parent_id = p.id)
        ORDER BY p.finished_at
        """
    )
    return [_row(r) for r in rows]


async def claim_next(agents: list[str], kinds: Sequence[str] = ()) -> dict[str, Any] | None:
    """Hand the next queued job for one of these agents to the worker: lowest priority number
    first, then oldest (one claimant wins). Keep this one query; per-kind exclusions (plans/11's
    one browse job at a time) belong in its WHERE clause."""
    rec = await get_pool().fetchrow(
        f"""
        UPDATE jobs SET status = 'running', started_at = NOW(), heartbeat_at = NOW()
        WHERE id = (
            SELECT id FROM jobs
            WHERE status = 'queued' AND agent = ANY($1::text[])
              -- An old worker would run a dispatch plan as a plain Claude job.
              AND (kind <> 'dispatch' OR kind = ANY($2::text[]))
              -- Hold Claude jobs while Pryce's plan limit is in effect (plans/10 P1.2).
              AND NOT (agent = 'claude' AND ({_PLAN_LIMIT_UNTIL}) IS NOT NULL)
            ORDER BY priority, created_at
            FOR UPDATE SKIP LOCKED
            LIMIT 1
        )
        RETURNING *
        """,
        agents,
        list(kinds),
    )
    return _row(rec) if rec else None


async def add_events(job_id: uuid.UUID, events: list[dict[str, Any]]) -> str | None:
    """Store streamed events and refresh the heartbeat. Returns the job's current status."""
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            status = await conn.fetchval(
                "UPDATE jobs SET heartbeat_at = NOW() WHERE id = $1 RETURNING status", job_id
            )
            if status is None:
                return None
            if events:
                await conn.executemany(
                    "INSERT INTO job_events (job_id, event) VALUES ($1, $2::jsonb)",
                    [(job_id, json.dumps(e)) for e in events],
                )
    return status


async def finish_job(
    job_id: uuid.UUID,
    status: str,
    result: str | None,
    error: str | None,
    agent_session_id: str | None,
    meta: dict[str, Any],
) -> dict[str, Any] | None:
    """Record the outcome, unless the job was already finalized (cancelled or timed out)."""
    rec = await get_pool().fetchrow(
        """
        UPDATE jobs SET status = $2, result = $3, error = $4, agent_session_id = $5,
               meta = $6::jsonb, finished_at = NOW()
        WHERE id = $1 AND status = 'running'
        RETURNING *
        """,
        job_id,
        status,
        result,
        error,
        agent_session_id,
        json.dumps(meta),
    )
    return _row(rec) if rec else None


async def keep_session(job_id: uuid.UUID, agent_session_id: str | None) -> None:
    """A cancelled job's late finish report still carries its agent session: keep it, so
    continue_job can resume the job with new directions (stop and redirect)."""
    if not agent_session_id:
        return
    await get_pool().execute(
        """
        UPDATE jobs SET agent_session_id = $2
        WHERE id = $1 AND status = 'cancelled' AND agent_session_id IS NULL
        """,
        job_id,
        agent_session_id,
    )


async def cancel_job(job_id: uuid.UUID) -> dict[str, Any] | None:
    rec = await get_pool().fetchrow(
        """
        UPDATE jobs SET status = 'cancelled', finished_at = COALESCE(finished_at, NOW())
        WHERE id = $1
          AND status IN ('queued', 'needs_approval', 'running', 'needs_input', 'paused')
        RETURNING *
        """,
        job_id,
    )
    return _row(rec) if rec else None


async def set_notify(job_id: uuid.UUID) -> bool:
    """Ask for a Pushover on finish. False if the job already finished (caller reads the result)."""
    rec = await get_pool().fetchval(
        """
        UPDATE jobs SET notify = TRUE
        WHERE id = $1 AND status IN ('queued', 'running')
        RETURNING id
        """,
        job_id,
    )
    return rec is not None


async def approve_job(job_id: uuid.UUID) -> dict[str, Any] | None:
    rec = await get_pool().fetchrow(
        "UPDATE jobs SET status = 'queued' WHERE id = $1 AND status = 'needs_approval' RETURNING *",
        job_id,
    )
    return _row(rec) if rec else None


async def update_outcome(
    job_id: uuid.UUID, result: str | None, meta_patch: dict[str, Any]
) -> dict[str, Any] | None:
    """Replace the result text and merge keys into meta (e.g. the PR a change job opened)."""
    rec = await get_pool().fetchrow(
        "UPDATE jobs SET result = COALESCE($2, result), meta = meta || $3::jsonb "
        "WHERE id = $1 RETURNING *",
        job_id,
        result,
        json.dumps(meta_patch),
    )
    return _row(rec) if rec else None


async def is_answered(job_id: uuid.UUID) -> bool:
    """A job carries on from this one: it stands, or was itself carried on after a stop."""
    return await get_pool().fetchval(
        """
        SELECT EXISTS (
            SELECT 1 FROM jobs f
            WHERE f.parent_id = $1
              AND (f.status NOT IN ('failed', 'timed_out', 'cancelled')
                   OR EXISTS (SELECT 1 FROM jobs n WHERE n.parent_id = f.id))
        )
        """,
        job_id,
    )


async def settle_ancestors(job_id: uuid.UUID, ci_state: str) -> None:
    """A fix-up's result is also its parents' result: they'd otherwise say "fixing" for good."""
    await get_pool().execute(
        """
        WITH RECURSIVE up AS (
            SELECT parent_id FROM jobs WHERE id = $1
            UNION ALL
            SELECT j.parent_id FROM jobs j JOIN up ON j.id = up.parent_id
        )
        UPDATE jobs SET meta = meta || jsonb_build_object('ci_state', $2::text)
        WHERE id IN (SELECT parent_id FROM up) AND meta->>'ci_state' = 'fixing'
        """,
        job_id,
        ci_state,
    )


async def card_for_job(job_id: uuid.UUID) -> uuid.UUID | None:
    """The board card a job belongs to: the backlog item that started it or any job above it."""
    return await get_pool().fetchval(
        """
        WITH RECURSIVE up AS (
            SELECT id, parent_id FROM jobs WHERE id = $1
            UNION ALL
            SELECT j.id, j.parent_id FROM jobs j JOIN up ON j.id = up.parent_id
        )
        SELECT b.id FROM backlog_items b JOIN up ON b.job_id = up.id LIMIT 1
        """,
        job_id,
    )


async def awaiting_ci() -> list[dict[str, Any]]:
    """Recent change jobs with an open PR whose CI result hasn't been handled yet."""
    rows = await get_pool().fetch(
        """
        SELECT * FROM jobs
        WHERE profile = 'change' AND status = 'succeeded'
          AND meta ? 'pr_url' AND meta ? 'head_sha' AND NOT meta ? 'ci_state'
          AND finished_at > NOW() - INTERVAL '6 hours'
        ORDER BY finished_at
        """
    )
    return [_row(r) for r in rows]
