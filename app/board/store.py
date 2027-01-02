"""Reads for the board: items with their job chains, and active jobs that have no item."""

import json
import uuid
from datetime import datetime
from typing import Any

from app.board.about import OPENING_CHARS
from app.board.autolink import UNMATCHED_BRANCHES
from app.db import get_pool

_CHAIN_CTE = """
    WITH RECURSIVE chain AS (
        SELECT b.id AS item_id, b.job_id, 0 AS depth
        FROM backlog_items b
        WHERE b.job_id IS NOT NULL AND b.status <> ALL($1::text[])
        UNION ALL
        SELECT c.item_id, j.id, c.depth + 1
        FROM chain c JOIN jobs j ON j.parent_id = c.job_id
    )
"""

_CHAINS = (
    _CHAIN_CTE
    + """
    SELECT c.item_id, c.depth, j.id, j.status, j.title, j.kind, j.requested_by, j.params, j.meta,
           j.created_at, j.started_at, j.finished_at
    FROM chain c JOIN jobs j ON j.id = c.job_id
    ORDER BY c.item_id, c.depth, j.created_at
"""
)

_ACTIVE = ("queued", "running", "needs_approval", "needs_input", "paused")

OFF_BOARD = ("dismissed", "stale", "parked")


def _job(rec) -> dict[str, Any]:
    d = dict(rec)
    for field in ("params", "meta"):
        if isinstance(d.get(field), str):
            d[field] = json.loads(d[field])
    return d


async def items() -> list[dict[str, Any]]:
    rows = await get_pool().fetch(
        """
        SELECT id, type, status, title, repos, effort, impact, rank, job_id, workstream_id,
               plan_id, plan_section, plan_version, part, short, short_for,
               left(summary, $2) AS opening,
               session_label, session_branch, pr_repo, pr_number,
               created_at, updated_at, decided_at
        FROM backlog_items WHERE status <> ALL($1::text[])
        ORDER BY rank NULLS LAST, created_at DESC
        """,
        list(OFF_BOARD),
        OPENING_CHARS,
    )
    return [dict(r) for r in rows]


# pinned by test_last_moves_ignores_what_noise_moves and test_each_counted_source_feeds_moved_at
MOVE_SOURCES = {
    "events": """
        SELECT e.item_id, e.at FROM card_events e
        WHERE e.kind NOT IN
            ('pr_link_ambiguous', 'merge_sent', 'merge_unsent', 'merge_refused')
    """,
    "decided": (
        "SELECT b.id, b.decided_at FROM backlog_items b WHERE b.status IN ('approved', 'done')"
    ),
    "jobs": """
        SELECT c.item_id, t.moved_at
        FROM chain c JOIN jobs j ON j.id = c.job_id
        CROSS JOIN LATERAL (VALUES (j.created_at), (j.started_at), (j.finished_at)) AS t (moved_at)
    """,
    "pr_merged": """
        SELECT b.id, s.merged_at
        FROM backlog_items b
        JOIN pr_snapshots s ON s.repo = lower(b.pr_repo) AND s.number = b.pr_number
        UNION ALL
        SELECT c.item_id, s.merged_at
        FROM chain c
        JOIN jobs j ON j.id = c.job_id
        JOIN backlog_items b ON b.id = c.item_id
        LEFT JOIN jobs r ON r.id = b.job_id
        JOIN pr_snapshots s
          ON s.repo = lower(COALESCE(j.params->>'repo', r.params->>'repo'))
         AND s.number = CASE WHEN j.meta->>'pr_number' ~ '^[0-9]{1,9}$'
                             THEN (j.meta->>'pr_number')::int END
    """,
    "sessions": """
        SELECT a.card_id, a.last_heard_at
        FROM agent_sessions a
        WHERE a.card_id IS NOT NULL
        UNION ALL
        SELECT b.id, a.last_heard_at
        FROM backlog_items b
        JOIN agent_sessions a ON a.branch = b.session_branch
        WHERE a.branch <> ALL($2::text[])
    """,
}

_ARMS = " UNION ALL ".join(
    f"SELECT item_id, moved_at, {str(name == 'sessions').upper()} AS heard "
    f"FROM ({arm}) AS {name} (item_id, moved_at)"
    for name, arm in MOVE_SOURCES.items()
)

MOVES = (
    _CHAIN_CTE
    + f"""
    SELECT m.item_id, MAX(m.moved_at) AS moved_at,
           MAX(m.moved_at) FILTER (WHERE NOT m.heard) AS turned_at
    FROM ({_ARMS}) m
    JOIN backlog_items b ON b.id = m.item_id AND b.status <> ALL($1::text[])
    WHERE m.moved_at IS NOT NULL
    GROUP BY m.item_id
"""
)


async def last_moves(turned: dict[uuid.UUID, datetime] | None = None) -> dict[uuid.UUID, datetime]:
    """Each card's newest move by id; `turned` is filled with the newest not from a session."""
    rows = await get_pool().fetch(MOVES, list(OFF_BOARD), sorted(UNMATCHED_BRANCHES))
    if turned is not None:
        turned.update({r["item_id"]: r["turned_at"] for r in rows if r["turned_at"]})
    return {r["item_id"]: r["moved_at"] for r in rows}


async def chains() -> dict[Any, list[dict[str, Any]]]:
    """Each item's jobs, first to last."""
    result: dict[Any, list[dict[str, Any]]] = {}
    for rec in await get_pool().fetch(_CHAINS, list(OFF_BOARD)):
        job = _job(rec)
        result.setdefault(job.pop("item_id"), []).append(job)
    return result


async def job_cards(job_ids: list[uuid.UUID]) -> list[dict[str, Any]]:
    """These jobs, each with the card whose chain it is in, None for a job on no card."""
    rows = await get_pool().fetch(
        _CHAIN_CTE
        + """
        SELECT j.id AS job_id, c.item_id AS card_id, j.params, j.meta
        FROM jobs j LEFT JOIN chain c ON c.job_id = j.id
        WHERE j.id = ANY($2::uuid[])
        """,
        [],
        job_ids,
    )
    return [_job(r) for r in rows]


async def card_pr_chains(card_ids: list[str]) -> list[dict[str, Any]]:
    """What names each card's PR: its own link and one row for each job in its chain."""
    rows = await get_pool().fetch(
        _CHAIN_CTE
        + """
        SELECT b.id AS card_id, b.status, b.pr_repo, b.pr_number, j.params, j.meta
        FROM backlog_items b
        LEFT JOIN chain c ON c.item_id = b.id
        LEFT JOIN jobs j ON j.id = c.job_id
        WHERE b.id = ANY($2::uuid[])
        ORDER BY b.id, c.depth, j.created_at
        """,
        [],
        card_ids,
    )
    return [_job(r) for r in rows]


async def active_jobs() -> list[dict[str, Any]]:
    """Unfinished jobs nothing has continued (a resumed job leaves its paused parent behind)."""
    rows = await get_pool().fetch(
        """
        SELECT j.id, j.status, j.title, j.kind, j.requested_by, j.params, j.meta,
               j.created_at, j.started_at, j.finished_at
        FROM jobs j
        WHERE j.status = ANY($1::text[])
          AND NOT EXISTS (SELECT 1 FROM jobs c WHERE c.parent_id = j.id)
        ORDER BY j.created_at DESC
        """,
        list(_ACTIVE),
    )
    return [_job(r) for r in rows]


async def working_jobs() -> list[dict[str, Any]]:
    rows = await get_pool().fetch(
        """
        SELECT id, status, title, kind, agent, model, profile, requested_by, params, meta,
               created_at, started_at
        FROM jobs
        WHERE status IN ('running', 'queued')
        ORDER BY COALESCE(started_at, created_at)
        """
    )
    return [_job(r) for r in rows]


async def questions(job_ids: list[Any]) -> dict[str, dict[str, Any]]:
    """What each job asks, with the answers it offers."""
    rows = await get_pool().fetch(
        """
        SELECT id, meta->>'question' AS question, meta->'choices' AS choices
        FROM jobs WHERE id = ANY($1::uuid[])
        """,
        job_ids,
    )
    return {
        str(r["id"]): {
            "question": r["question"],
            "choices": json.loads(r["choices"]) if r["choices"] else [],
        }
        for r in rows
        if r["question"]
    }


async def finished_since(hours: int) -> list[dict[str, Any]]:
    rows = await get_pool().fetch(
        """
        SELECT id, status, title, params->>'repo' AS repo, finished_at
        FROM jobs
        WHERE finished_at > NOW() - make_interval(hours => $1)
          AND status IN ('succeeded', 'failed', 'timed_out')
        ORDER BY finished_at DESC
        """,
        hours,
    )
    return [dict(r) for r in rows]


async def pr_snapshots() -> dict[tuple[str, int], dict[str, Any]]:
    rows = await get_pool().fetch(
        """
        SELECT repo, number, state, head_sha, merged_at, additions, deletions, checks,
               review_verdict, review_source, review_url, fetched_at, attempted_at, failures
        FROM pr_snapshots
        """
    )
    return {(r["repo"], r["number"]): dict(r) | {"checks": _checks(r["checks"])} for r in rows}


def _checks(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


async def save_pr_snapshot(key: tuple[str, int], snap: dict[str, Any]) -> None:
    await get_pool().execute(
        """
        INSERT INTO pr_snapshots (repo, number, state, head_sha, merged_at, additions, deletions,
                                  checks, review_verdict, review_source, review_url,
                                  fetched_at, attempted_at, failures)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10, $11, NOW(), NOW(), 0)
        ON CONFLICT (repo, number) DO UPDATE SET
            state = EXCLUDED.state, head_sha = EXCLUDED.head_sha,
            merged_at = EXCLUDED.merged_at, additions = EXCLUDED.additions,
            deletions = EXCLUDED.deletions, checks = EXCLUDED.checks,
            review_verdict = EXCLUDED.review_verdict, review_source = EXCLUDED.review_source,
            review_url = EXCLUDED.review_url, fetched_at = NOW(), attempted_at = NOW(),
            failures = 0
        """,
        key[0],
        key[1],
        snap["state"],
        snap["head_sha"],
        snap["merged_at"],
        snap["additions"],
        snap["deletions"],
        None if snap["checks"] is None else json.dumps(snap["checks"]),
        snap["review_verdict"],
        snap["review_source"],
        snap["review_url"],
    )


async def record_pr_failure(key: tuple[str, int]) -> None:
    """A failed fetch: the last good read, if any, stays as it was."""
    await get_pool().execute(
        """
        INSERT INTO pr_snapshots (repo, number, attempted_at, failures) VALUES ($1, $2, NOW(), 1)
        ON CONFLICT (repo, number) DO UPDATE SET
            attempted_at = NOW(), failures = pr_snapshots.failures + 1
        """,
        key[0],
        key[1],
    )


async def latest_review(repo: str, number: int) -> dict[str, Any] | None:
    """The newest finished review job on a PR; repo is matched lower-case."""
    rec = await get_pool().fetchrow(
        """
        SELECT agent, result, meta FROM jobs
        WHERE profile = 'review' AND status = 'succeeded' AND result IS NOT NULL
          AND lower(params->>'repo') = $1 AND params->>'pr_number' = $2
        ORDER BY finished_at DESC NULLS LAST
        LIMIT 1
        """,
        repo.lower(),
        str(number),
    )
    return _job(rec) if rec else None
