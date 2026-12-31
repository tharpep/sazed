"""Postgres access for backlog_items (migration 005), plus dedupe helpers."""

import json
import re
import uuid
from datetime import timedelta
from difflib import SequenceMatcher
from typing import Any

import asyncpg

from app.board import names
from app.db import get_pool

TYPES = ("idea", "bug", "gap", "optimization", "planned", "known_issue", "guard")
OPEN = ("new", "shortlisted")
STATUSES = ("new", "shortlisted", "approved", "done", "dismissed", "stale", "parked")
_TAKEABLE = (*OPEN, "approved")

_STOP = set(
    "a an the and or for to of in on with into via by is are be use using add support new "
    "better improve your my sazed homelab".split()
)


def fingerprint(title: str) -> str:
    """Sorted significant words: 'Add Proxmox Backup Server' -> 'backup proxmox server'."""
    words = re.findall(r"[a-z0-9]+", title.lower())
    return " ".join(sorted({w for w in words if w not in _STOP and len(w) > 1}))


def similar(a: str, b: str) -> bool:
    """Two titles describe the same thing (same fingerprint, or close wording/word overlap)."""
    fa, fb = fingerprint(a), fingerprint(b)
    if not fa or not fb:
        return False
    if fa == fb:
        return True
    wa, wb = set(fa.split()), set(fb.split())
    overlap = len(wa & wb) / max(1, min(len(wa), len(wb)))
    return overlap >= 0.75 or SequenceMatcher(None, a.lower(), b.lower()).ratio() >= 0.82


_PART_KEPT_WITHIN_A_PROJECT = (
    "part = CASE WHEN (SELECT project_id FROM workstreams WHERE id = backlog_items.workstream_id) "
    "IS NOT DISTINCT FROM (SELECT project_id FROM workstreams WHERE id = ${n}) THEN part END"
)


def _row(rec) -> dict[str, Any]:
    d = dict(rec)
    if isinstance(d.get("sources"), str):
        d["sources"] = json.loads(d["sources"])
    if isinstance(d.get("job_meta"), str):
        d["job_meta"] = json.loads(d["job_meta"])
    if isinstance(d.get("job_params"), str):
        d["job_params"] = json.loads(d["job_params"])
    if "short" in d:
        d["short"] = names.shown(d)
        d.pop("short_for", None)
    return d


_SELECT = """
    SELECT b.*, j.status AS job_status, j.meta AS job_meta, j.params AS job_params
    FROM backlog_items b LEFT JOIN jobs j ON j.id = b.job_id
"""


async def list_items(
    type_: str | None = None, view: str = "open", limit: int = 200
) -> list[dict[str, Any]]:
    """view: open (new, shortlisted), done, dismissed (dismissed, stale), parked or all."""
    statuses = {
        "open": list(OPEN),
        "done": ["approved", "done"],
        "dismissed": ["dismissed", "stale"],
        "parked": ["parked"],
        "all": list(STATUSES),
    }[view]
    rows = await get_pool().fetch(
        _SELECT
        + """
        WHERE ($1::text IS NULL OR b.type = $1) AND b.status = ANY($2::text[])
        ORDER BY b.rank NULLS LAST, b.created_at DESC
        LIMIT $3
        """,
        type_,
        statuses,
        limit,
    )
    return [_row(r) for r in rows]


async def get_item(item_id: uuid.UUID) -> dict[str, Any] | None:
    rec = await get_pool().fetchrow(_SELECT + " WHERE b.id = $1", item_id)
    return _row(rec) if rec else None


async def all_titles() -> list[str]:
    """Every title ever recorded, dismissed and stale included (the scout must not repeat them)."""
    return [r["title"] for r in await get_pool().fetch("SELECT title FROM backlog_items")]


async def find_duplicate(
    title: str, statuses: tuple[str, ...] | None = None
) -> dict[str, Any] | None:
    """First recorded item whose title is similar; `statuses` limits the search (default: all)."""
    rows = await get_pool().fetch(
        "SELECT id, title, status FROM backlog_items WHERE $1::text[] IS NULL OR status = ANY($1)",
        list(statuses) if statuses else None,
    )
    for rec in rows:
        if similar(title, rec["title"]):
            return dict(rec)
    return None


async def create_item(
    *,
    type_: str,
    title: str,
    source: str,
    summary: str = "",
    why: str = "",
    repos: list[str] | None = None,
    effort: str | None = None,
    impact: str | None = None,
    sources: list[str] | None = None,
    workstream_id: uuid.UUID | None = None,
    plan_id: uuid.UUID | None = None,
    plan_section: str | None = None,
    plan_version: int | None = None,
    part: str | None = None,
    note: str | None = None,
    db: asyncpg.Connection | asyncpg.Pool | None = None,
    id: uuid.UUID | None = None,
) -> dict[str, Any]:
    given = () if id is None else (id,)
    column, value = (", id", ", $17") if given else ("", "")
    rec = await (db or get_pool()).fetchrow(
        f"""
        INSERT INTO backlog_items
            (type, title, summary, why, repos, effort, impact, sources, fingerprint, source,
             workstream_id, plan_id, plan_section, plan_version, part, note{column})
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10, $11, $12, $13, $14, $15, $16{value})
        RETURNING *
        """,
        type_,
        title.strip(),
        summary.strip(),
        why.strip(),
        repos or [],
        effort,
        impact,
        json.dumps(sources or []),
        fingerprint(title),
        source,
        workstream_id,
        plan_id,
        plan_section,
        plan_version,
        part,
        note,
        *given,
    )
    names.name_soon()
    return _row(rec)


async def write_item(
    db: asyncpg.Connection | asyncpg.Pool, item_id: uuid.UUID, **fields: Any
) -> bool:
    """update_item's write alone, for a caller's transaction; ranks are renumbered after it."""
    allowed = {
        "status",
        "note",
        "rank",
        "job_id",
        "type",
        "title",
        "summary",
        "why",
        "repos",
        "effort",
        "impact",
        "workstream_id",
        "plan_id",
        "plan_section",
        "plan_version",
        "part",
        "session_label",
        "session_branch",
        "pr_repo",
        "pr_number",
    }
    sets, args = [], []
    for key, value in fields.items():
        if key not in allowed:
            raise ValueError(f"can't update {key}")
        args.append(value)
        sets.append(f"{key} = ${len(args)}")
        if key == "workstream_id" and "part" not in fields:
            sets.append(_PART_KEPT_WITHIN_A_PROJECT.format(n=len(args)))
    if "status" in fields and fields["status"] in ("approved", "dismissed", "done"):
        sets.append("decided_at = NOW()")
    if "title" in fields:
        args.append(fingerprint(fields["title"]))
        sets.append(f"fingerprint = ${len(args)}")
    args.append(item_id)
    rec = await db.fetchrow(
        f"UPDATE backlog_items SET {', '.join(sets)}, updated_at = NOW() "
        f"WHERE id = ${len(args)} RETURNING id",
        *args,
    )
    return rec is not None


async def update_item(item_id: uuid.UUID, **fields: Any) -> dict[str, Any] | None:
    found = await write_item(get_pool(), item_id, **fields)
    if found and "title" in fields:
        names.name_soon()
    if found and "status" in fields:
        await normalize_ranks()  # leaving (or re-entering) the open views shifts the order
    return await get_item(item_id) if found else None


async def take_item(
    item_id: uuid.UUID,
    *,
    label: str,
    branch: str | None,
    suggested: str,
    own_label: str | None,
    take_over: bool,
    holds: timedelta,
) -> bool:
    """Put an open card on this session in one statement, so two sessions cannot both get it."""
    row = await get_pool().fetchrow(
        """
        UPDATE backlog_items
        SET session_label = $2, session_branch = COALESCE($3::text, session_branch, $4),
            updated_at = NOW()
        WHERE id = $1 AND status = ANY($5::text[])
          AND ($6::bool OR session_label IS NULL OR updated_at <= NOW() - $7::interval
               OR CASE WHEN $8::text IS NULL THEN session_branch = $3::text
                       ELSE session_label = $8::text END)
        RETURNING id
        """,
        item_id,
        label,
        branch,
        suggested,
        list(_TAKEABLE),
        take_over,
        holds,
        own_label,
    )
    return row is not None


PLAN_STATE_COLUMNS = (
    "plan_approved_at",
    "plan_approved_by",
    "plan_approved_plan_id",
    "plan_approved_section",
    "plan_approved_version",
    "started_at",
    "started_by",
)


async def lock_status(conn: asyncpg.Connection, item_id: uuid.UUID) -> str | None:
    """The item's status, with its row locked until the transaction ends, so two approvals or
    starts on one card cannot both record."""
    return await conn.fetchval("SELECT status FROM backlog_items WHERE id = $1 FOR UPDATE", item_id)


async def lock_item(conn: asyncpg.Connection, item_id: uuid.UUID) -> dict[str, Any]:
    """What finishing a card checks and adds to, its row locked until the transaction ends."""
    row = await conn.fetchrow(
        "SELECT status, session_label, note FROM backlog_items WHERE id = $1 FOR UPDATE", item_id
    )
    return dict(row)


async def set_plan_state(conn: asyncpg.Connection, item_id: uuid.UUID, **fields: Any) -> None:
    sets, args = [], []
    for key, value in fields.items():
        if key not in PLAN_STATE_COLUMNS:
            raise ValueError(f"can't set {key}")
        args.append(value)
        sets.append(f"{key} = ${len(args)}")
    args.append(item_id)
    await conn.execute(
        f"UPDATE backlog_items SET {', '.join(sets)}, updated_at = NOW() WHERE id = ${len(args)}",
        *args,
    )


_LINK_FIELDS = (
    "SELECT id, title, status, repos, session_branch, pr_repo, pr_number FROM backlog_items"
)
# A prefix or a branch shared by more cards than this is ambiguous long before the cap.
_LINK_LOOKUP_LIMIT = 20


async def cards_by_id_prefix(prefixes: list[str]) -> list[dict[str, Any]]:
    """Cards whose id starts with any of these lowercase hex prefixes (full uuids included)."""
    if not prefixes:
        return []
    rows = await get_pool().fetch(
        _LINK_FIELDS + " WHERE id::text LIKE ANY($1::text[]) LIMIT $2",
        [f"{p}%" for p in prefixes],
        _LINK_LOOKUP_LIMIT * len(prefixes),
    )
    return [dict(r) for r in rows]


async def cards_by_branch(branch: str) -> list[dict[str, Any]]:
    rows = await get_pool().fetch(
        _LINK_FIELDS + " WHERE session_branch = $1 ORDER BY created_at LIMIT $2",
        branch,
        _LINK_LOOKUP_LIMIT,
    )
    return [dict(r) for r in rows]


async def link_pr(
    conn: asyncpg.Connection, item_id: uuid.UUID, repo: str, number: int, branch: str | None
) -> bool:
    """Put an open card on this PR unless it already holds one, keeping a branch it has. The
    condition makes two racing events link it once: the loser updates nothing."""
    row = await conn.fetchrow(
        """
        UPDATE backlog_items
        SET pr_repo = $2, pr_number = $3, session_branch = COALESCE(session_branch, $4),
            updated_at = NOW()
        WHERE id = $1 AND pr_number IS NULL AND status = ANY($5::text[])
        RETURNING id
        """,
        item_id,
        repo,
        number,
        branch,
        list(OPEN),
    )
    return row is not None


async def close_for_merged_pr(repo: str, number: int) -> list[uuid.UUID]:
    """Close the open cards linked to a merged PR. Job-driven cards are approved, so not open."""
    rows = await get_pool().fetch(
        """
        UPDATE backlog_items SET status = 'done', decided_at = NOW(), updated_at = NOW()
        WHERE lower(pr_repo) = lower($1) AND pr_number = $2
          AND status = ANY($3::text[])
        RETURNING id
        """,
        repo,
        number,
        list(OPEN),
    )
    if rows:
        await normalize_ranks()
    return [r["id"] for r in rows]


async def mark_stale(days: int = 30) -> int:
    """Open ideas nobody acted on go stale (kept for dedupe, out of the open list). An approved
    or started card was acted on, though its status stays new."""
    result = await get_pool().execute(
        f"""
        UPDATE backlog_items SET status = 'stale', updated_at = NOW()
        WHERE type = 'idea' AND status = 'new' AND created_at < NOW() - INTERVAL '{int(days)} days'
          AND plan_approved_at IS NULL AND started_at IS NULL
        """
    )
    return int(result.split()[-1])


# Priority (rank) is Pryce's saved pick-up order across open items: 1 = next. It changes only when
# he moves something, and stays contiguous: items that leave the open views give up their rank.
async def _renumber(conn, ordered_ids: list[uuid.UUID]) -> None:
    await conn.execute(
        """
        UPDATE backlog_items SET rank = NULL
        WHERE rank IS NOT NULL AND (status <> ALL($1::text[]) OR id <> ALL($2::uuid[]))
        """,
        list(OPEN),
        ordered_ids,
    )
    for n, item_id in enumerate(ordered_ids, start=1):
        await conn.execute(
            "UPDATE backlog_items SET rank = $2 WHERE id = $1 AND rank IS DISTINCT FROM $2",
            item_id,
            n,
        )


async def _ranked_open(conn) -> list[uuid.UUID]:
    rows = await conn.fetch(
        """
        SELECT id FROM backlog_items
        WHERE rank IS NOT NULL AND status = ANY($1::text[])
        ORDER BY rank, created_at
        """,
        list(OPEN),
    )
    return [r["id"] for r in rows]


async def normalize_ranks() -> None:
    """Close gaps after items are approved, done or dismissed."""
    async with get_pool().acquire() as conn, conn.transaction():
        await _renumber(conn, await _ranked_open(conn))


async def move_item(item_id: uuid.UUID, position: int | None) -> dict[str, Any] | None:
    """Put an open item at `position` (1 = top; past the end = last), or unrank it with None."""
    async with get_pool().acquire() as conn, conn.transaction():
        status = await conn.fetchval("SELECT status FROM backlog_items WHERE id = $1", item_id)
        if status is None:
            return None
        if status not in OPEN:
            raise ValueError(f"item is {status}; only open items have a priority")
        order = [i for i in await _ranked_open(conn) if i != item_id]
        if position is not None:
            order.insert(max(0, min(position - 1, len(order))), item_id)
        await _renumber(conn, order)
    return await get_item(item_id)
