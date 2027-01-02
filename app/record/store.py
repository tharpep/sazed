"""Postgres access for change_record (migration 050) and the approvals it holds or consumes."""

import hashlib
import json
import logging
import re
import uuid
from datetime import datetime
from typing import Any, Literal, NamedTuple

from asyncpg import Record

from app.abilities import CLASSIFICATIONS, TAINTING_CALLS, Classification
from app.abilities.undo import RECIPES
from app.agent.context import (
    FILER_ONLY_TOOLS,
    FILING_TOOL,
    PUT_TOOL,
    START_TOOL,
    STOP_TOOL,
    TAKE_OFF_TOOL,
    UNDO_ONLY_TOOLS,
    UNDO_TOOL,
    ToolContext,
)
from app.db import get_pool
from app.policy import Decision, snapshot

logger = logging.getLogger(__name__)

PENDING_CONFIRMATIONS = "status = 'pending' AND created_at > NOW() - INTERVAL '10 minutes'"
SUMMARY_CHARS = 300
EFFECT_CHARS = 200
_NUL_ESCAPE = re.compile(r"(?<!\\)((?:\\\\)*)\\u0000")


class HeldCall(NamedTuple):
    approval_id: str
    is_new: bool


def _jsonb(value: Any) -> str:
    return _NUL_ESCAPE.sub(r"\1", json.dumps(value))


def args_hash(args: dict[str, Any]) -> str:
    canonical = json.dumps(args, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def held_payload(
    ctx: ToolContext, tool: str, args: dict[str, Any], decision: Decision
) -> dict[str, Any]:
    payload = {
        "tool": tool,
        "args": args,
        "args_hash": args_hash(args),
        "actor": ctx.actor,
        "session_id": ctx.session_id,
        "run_id": ctx.run_id,
        "interactive": ctx.interactive,
        "reason": decision.reason,
        "tainted": ctx.tainted,
    }
    if tool in UNDO_ONLY_TOOLS or ctx.undo_of is not None:
        payload["undo_of"] = ctx.undo_of
    return payload


def level(ctx: ToolContext) -> str:
    """The autonomy line in force for a call: the batch's snapshot, else the settings now."""
    return "strict" if (ctx.policy or snapshot()).autonomy_line_strict else "standard"


def _answered(result_summary: str | None, key: str = "path") -> str | None:
    try:
        value = json.loads(result_summary or "").get(key)
    except (ValueError, AttributeError):
        return None
    return value if isinstance(value, str) else None


def _restored(result_summary: str | None) -> tuple[str, str] | None:
    """The inbox path and version an un-file put back, from its full result."""
    try:
        restored = json.loads(result_summary or "")
        path, version = restored["path"], restored["version"]
    except (ValueError, KeyError, TypeError):
        return None
    return (path, version) if isinstance(path, str) and isinstance(version, str) else None


def _insert_row(status: str, undoes: bool) -> str:
    return (
        "INSERT INTO change_record"
        " (actor, session_id, run_id, interactive, approval_id, tool, args, ability, class,"
        f" outward, decision, reason, tainted, level, {'undo_of, ' if undoes else ''}status)"
        " VALUES ($1, $2::uuid, $3, $4, $5, $6, $7::jsonb, $8, $9, $10, $11, $12, $13, $14,"
        f" {'$15, ' if undoes else ''}'{status}') RETURNING id"
    )


def _row_params(
    ctx: ToolContext,
    approval: str | None,
    tool: str,
    args: dict[str, Any],
    c: Classification | None,
    decision: Decision,
) -> tuple:
    return (
        ctx.actor,
        ctx.session_id,
        ctx.run_id,
        ctx.interactive,
        approval,
        tool,
        _jsonb(args),
        c.ability if c else None,
        c.cls if c else None,
        c.outward if c else None,
        decision.verdict,
        decision.reason,
        ctx.tainted,
        level(ctx),
        *(() if ctx.undo_of is None else (ctx.undo_of,)),
    )


async def open_row(
    ctx: ToolContext,
    tool: str,
    args: dict[str, Any],
    c: Classification | None,
    decision: Decision,
) -> int:
    """Insert a 'checked' row for a call about to run and return its id."""
    return await get_pool().fetchval(
        _insert_row("checked", ctx.undo_of is not None),
        *_row_params(ctx, ctx.approval, tool, args, c, decision),
    )


async def run_tainted(run_id: str, session_id: str | None) -> bool:
    """True when this run or one of its session's two latest-started others read outside content."""
    names = sorted(name for name, c in CLASSIFICATIONS.items() if c.taints)
    try:
        return await get_pool().fetchval(
            "SELECT EXISTS (SELECT 1 FROM change_record"
            " WHERE tool = ANY($3::text[] || $4::text[])"
            " AND status NOT IN ('held', 'denied', 'expired') AND run_id IN ("
            "SELECT $1::text UNION ALL (SELECT run_id FROM change_record"
            " WHERE session_id = $2::uuid AND run_id IS NOT NULL AND run_id <> $1::text"
            " GROUP BY run_id ORDER BY min(at) DESC LIMIT 2)))",
            run_id,
            session_id,
            names,
            TAINTING_CALLS,
        )
    except Exception:
        logger.warning("run %s could not be checked for taint", run_id, exc_info=True)
        return True


def _inverse(tool: str, args: Any, result_summary: str | None) -> dict[str, Any] | None:
    """The tool's recipe applied to the full result; None when it has none, or it fails."""
    recipe = RECIPES.get(tool)
    if recipe is None:
        return None
    try:
        if isinstance(args, str):
            args = json.loads(args)
        result = json.loads(result_summary or "")
        return recipe(args, result) if isinstance(result, dict) else None
    except Exception:
        logger.warning("the undo recipe for %s failed", tool, exc_info=True)
        return None


async def close_row(
    row_id: int, status: Literal["done", "failed"], result_summary: str | None
) -> None:
    """Set a row's outcome; a failure is logged, since the tool already ran."""
    summary = None if result_summary is None else result_summary[:SUMMARY_CHARS]
    try:
        row = await get_pool().fetchrow(
            "UPDATE change_record SET status = $2, result_summary = $3, finished_at = now()"
            " WHERE id = $1 RETURNING tool, args",
            row_id,
            status,
            summary,
        )
        tool = row["tool"]
        target = version = effect = None
        if status == "done" and tool == FILING_TOOL and (filed := _answered(result_summary)):
            target, effect = filed, f"filed note {filed}"
        elif status == "done" and tool == UNDO_TOOL and (restored := _restored(result_summary)):
            (target, version), effect = restored, f"unfiled note {restored[0]}"
        elif status == "done" and tool == PUT_TOOL and (listed := _answered(result_summary)):
            target, effect = listed, "put a link on a list"
        elif status == "done" and tool == START_TOOL and (begun := _answered(result_summary)):
            target, effect = begun, "started a list from saved links"
        elif (
            status == "done"
            and tool == TAKE_OFF_TOOL
            and (back := _answered(result_summary, "note"))
        ):
            target, effect = back, "took a link off a list"
        elif status == "done" and tool == STOP_TOOL and (back := _answered(result_summary, "note")):
            target, effect = back, "took back a list it started"
        undo = _inverse(tool, row["args"], result_summary) if status == "done" else None
        if target is not None or undo is not None:
            await get_pool().execute(
                "UPDATE change_record SET target = $2, effect = $3, undo = $4::jsonb,"
                " target_version = $5 WHERE id = $1",
                row_id,
                target,
                None if effect is None else effect[:EFFECT_CHARS],
                None if undo is None else _jsonb(undo),
                version,
            )
    except Exception:
        logger.warning("change_record row %s could not be closed", row_id, exc_info=True)


async def sweep_interrupted(timeout_s: int) -> int:
    """Close rows left 'checked' past the timeout as interrupted; returns how many."""
    rows = await get_pool().fetch(
        "UPDATE change_record SET status = 'interrupted', finished_at = now(),"
        " result_summary = 'the process stopped before the call finished'"
        " WHERE status = 'checked' AND at < now() - make_interval(secs => $1) RETURNING id",
        float(timeout_s),
    )
    return len(rows)


def _same_call(tool: str, payload: dict[str, Any]) -> tuple[str, str]:
    """The payload key that makes two holds one call: the note path for the filer's tools."""
    if tool in FILER_ONLY_TOOLS:
        return "payload->'args'->>'path'", str(payload["args"].get("path"))
    return "payload->>'args_hash'", payload["args_hash"]


async def hold(
    ctx: ToolContext,
    tool: str,
    args: dict[str, Any],
    c: Classification | None,
    decision: Decision,
) -> HeldCall:
    """Hold a call for Pryce in one transaction, or return its pending twin (not new)."""
    payload = held_payload(ctx, tool, args, decision)
    same_call, call_key = _same_call(tool, payload)
    async with get_pool().acquire() as conn, conn.transaction():
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended("
            "coalesce($1::text, '') || ':' || $2::text || ':' || $3::text, 0))",
            ctx.session_id,
            tool,
            call_key,
        )
        approval_id = await conn.fetchval(
            "INSERT INTO approvals (kind, title, requested_by, payload)"
            " SELECT 'held_action', $1::text, $2::text, $3::jsonb"
            " WHERE NOT EXISTS (SELECT 1 FROM approvals WHERE kind = 'held_action'"
            " AND status = 'pending' AND expires_at > now()"
            " AND payload->>'session_id' IS NOT DISTINCT FROM $4::text"
            f" AND payload->>'tool' = $5::text AND {same_call} = $6::text)"
            " RETURNING id",
            f"{ctx.actor} wants to run {tool}",
            f"{ctx.actor}:{ctx.session_id}",
            _jsonb(payload),
            ctx.session_id,
            tool,
            call_key,
        )
        if approval_id is None:
            twin = await conn.fetchval(
                "SELECT id FROM approvals WHERE kind = 'held_action' AND status = 'pending'"
                " AND expires_at > now() AND payload->>'session_id' IS NOT DISTINCT FROM $1::text"
                f" AND payload->>'tool' = $2::text AND {same_call} = $3::text"
                " ORDER BY created_at LIMIT 1",
                ctx.session_id,
                tool,
                call_key,
            )
            if twin is not None:
                return HeldCall(str(twin), is_new=False)
            approval_id = await conn.fetchval(
                "INSERT INTO approvals (kind, title, requested_by, payload)"
                " VALUES ('held_action', $1, $2, $3::jsonb) RETURNING id",
                f"{ctx.actor} wants to run {tool}",
                f"{ctx.actor}:{ctx.session_id}",
                _jsonb(payload),
            )
        await conn.fetchval(
            _insert_row("held", ctx.undo_of is not None),
            *_row_params(ctx, str(approval_id), tool, args, c, decision),
        )
    return HeldCall(str(approval_id), is_new=True)


async def consume_approval(
    approval: str, tool: str, args: dict[str, Any], session_id: str | None, actor: str | None = None
) -> bool:
    """Use up an approved held action, or a confirmed pending action, for exactly this call."""
    try:
        approval_uuid = uuid.UUID(approval)
    except ValueError:
        return False
    used = await get_pool().fetchval(
        "WITH a AS (UPDATE approvals SET consumed_at = now()"
        " WHERE id = $1 AND kind = 'held_action' AND status = 'approved'"
        " AND consumed_at IS NULL AND payload->>'tool' = $2 AND payload->'args' = $3::jsonb"
        " AND payload->>'session_id' IS NOT DISTINCT FROM $4::uuid::text"
        " AND payload->>'actor' IS NOT DISTINCT FROM $5::text"
        " RETURNING id),"
        " p AS (UPDATE pending_actions SET consumed_at = now()"
        " WHERE id = $1 AND status = 'confirmed' AND consumed_at IS NULL"
        " AND tool_name = $2 AND tool_input = $3::jsonb AND session_id = $4::uuid"
        " RETURNING id)"
        " SELECT count(*) FROM (SELECT id FROM a UNION ALL SELECT id FROM p) used",
        approval_uuid,
        tool,
        _jsonb(args),
        session_id,
        actor,
    )
    return used == 1


async def settle_held(approval_id: str, status: Literal["released", "denied", "expired"]) -> bool:
    """End a held row; False when it was already settled."""
    moved = await get_pool().fetchval(
        "UPDATE change_record SET status = $2, finished_at = now()"
        " WHERE approval_id = $1 AND status = 'held' RETURNING id",
        approval_id,
        status,
    )
    return moved is not None


async def held_filing(path: str) -> str | None:
    """The pending, unexpired held approval for filing this note path, if there is one."""
    approval_id = await get_pool().fetchval(
        "SELECT id FROM approvals WHERE kind = 'held_action' AND status = 'pending'"
        " AND expires_at > now() AND payload->>'tool' = ANY($1::text[])"
        " AND payload->'args'->>'path' = $2::text ORDER BY created_at LIMIT 1",
        sorted(FILER_ONLY_TOOLS),
        path,
    )
    return None if approval_id is None else str(approval_id)


async def pending_held() -> list[dict[str, Any]]:
    """Each pending, unexpired held action: its id, title and when it was held, oldest first."""
    rows = await get_pool().fetch(
        "SELECT id::text AS id, title, created_at FROM approvals"
        " WHERE kind = 'held_action' AND status = 'pending' AND expires_at > now()"
        " ORDER BY created_at"
    )
    return [dict(r) for r in rows]


async def confirmations_pending() -> int:
    """The chat confirmations that still wait for a yes, by the ten-minute window chat applies."""
    return await get_pool().fetchval(
        f"SELECT count(*) FROM pending_actions WHERE {PENDING_CONFIRMATIONS}"
    )


async def held_count(session_id: str) -> int:
    """The held actions of one session that still wait for Pryce."""
    return await get_pool().fetchval(
        "SELECT count(*) FROM approvals WHERE kind = 'held_action' AND status = 'pending'"
        " AND payload->>'session_id' = $1",
        session_id,
    )


async def held_tools(session_id: str) -> list[str]:
    """The tools of one session's pending held actions, each once, oldest first."""
    rows = await get_pool().fetch(
        "SELECT payload->>'tool' AS tool FROM approvals WHERE kind = 'held_action'"
        " AND status = 'pending' AND payload->>'session_id' = $1"
        " GROUP BY payload->>'tool' ORDER BY min(created_at)",
        session_id,
    )
    return [r["tool"] for r in rows]


async def reopen_held(approval_id: str) -> bool:
    """Put a released row back to held; False when it was not released."""
    moved = await get_pool().fetchval(
        "UPDATE change_record SET status = 'held', finished_at = NULL,"
        " verdict = NULL, verdict_at = NULL"
        " WHERE approval_id = $1 AND status = 'released' RETURNING id",
        approval_id,
    )
    return moved is not None


DIGEST_LINE = (
    "actor IN ('automation', 'think') AND class IS DISTINCT FROM 'read' AND ("
    "(status = 'done' AND approval_id IS NULL)"
    " OR status IN ('held', 'released', 'denied', 'expired')"
    " OR (status IN ('failed', 'interrupted') AND approval_id IS NULL))"
)
RUN_LINE = "status IN ('error', 'missed')"
_UUID_TEXT = "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
RELEASE_IN_FLIGHT = (
    "(status = 'released' AND EXISTS (SELECT 1 FROM change_record rel"
    " WHERE rel.approval_id = change_record.approval_id AND rel.status = 'checked'))"
)
FineState = Literal["marked", "already", "held", "missing"]


async def digest_records(start: datetime, end: datetime) -> list[Record]:
    """The digest's lines in the window plus the terminal rows that settled their asks."""
    return await get_pool().fetch(
        f"WITH lines AS (SELECT * FROM change_record WHERE {DIGEST_LINE}"
        " AND at >= $1 AND at < $2),"
        " every AS (SELECT * FROM lines UNION ALL SELECT * FROM change_record"
        " WHERE approval_id IN (SELECT approval_id FROM lines WHERE status <> 'held')"
        " AND status IN ('done', 'failed', 'interrupted'))"
        " SELECT c.id, c.at, c.actor, c.run_id, c.approval_id, c.tool, c.decision, c.reason,"
        " c.status, c.result_summary, c.effect, c.target, c.verdict,"
        " (c.status = 'done' AND c.undo IS NOT NULL AND NOT EXISTS (SELECT 1 FROM change_record u"
        " WHERE u.undo_of = c.id AND u.status = 'checked')) AS undo,"
        " EXISTS (SELECT 1 FROM change_record u"
        " WHERE u.undo_of = c.id AND u.status = 'done') AS undo_of,"
        " coalesce(by_run.name, by_session.name) AS automation_name"
        " FROM every c LEFT JOIN automation_runs rr"
        f" ON rr.id = CASE WHEN c.run_id ~ '{_UUID_TEXT}' THEN c.run_id::uuid END"
        " LEFT JOIN automations by_run ON by_run.id = rr.automation_id"
        " LEFT JOIN LATERAL (SELECT a.name FROM automation_runs r JOIN automations a"
        " ON a.id = r.automation_id WHERE c.actor = 'automation' AND r.session_id = c.session_id"
        " ORDER BY r.started_at DESC LIMIT 1) by_session ON true"
        " ORDER BY c.at DESC, c.id DESC",
        start,
        end,
    )


async def digest_runs(start: datetime, end: datetime) -> list[Record]:
    """Failed and missed automation runs started in the window, which leave no record row."""
    return await get_pool().fetch(
        "SELECT r.id, r.automation_id, a.name, r.status, r.error, r.started_at AS at, r.verdict"
        " FROM automation_runs r JOIN automations a ON a.id = r.automation_id"
        f" WHERE r.{RUN_LINE} AND r.started_at >= $1 AND r.started_at < $2"
        " ORDER BY r.started_at DESC",
        start,
        end,
    )


async def mark_fine(
    kind: Literal["record", "run"], key: int | uuid.UUID
) -> tuple[FineState, datetime | None]:
    """Record the 'fine' verdict once on a digest line; say why when nothing was marked."""
    table, line, markable = (
        (
            "change_record",
            DIGEST_LINE,
            f"{DIGEST_LINE} AND status <> 'held' AND NOT {RELEASE_IN_FLIGHT}",
        )
        if kind == "record"
        else ("automation_runs", RUN_LINE, RUN_LINE)
    )
    pool = get_pool()
    marked = await pool.fetchval(
        f"UPDATE {table} SET verdict = 'fine', verdict_at = now()"
        f" WHERE id = $1 AND {markable} AND verdict IS NULL RETURNING verdict_at",
        key,
    )
    if marked is not None:
        return "marked", marked
    status = (
        f"CASE WHEN status = 'held' OR {RELEASE_IN_FLIGHT} THEN 'held' ELSE status END"
        if kind == "record"
        else "status"
    )
    seen = await pool.fetchrow(
        f"SELECT {status} AS status, verdict_at FROM {table} WHERE id = $1 AND {line}", key
    )
    if seen is None:
        return "missing", None
    if seen["status"] == "held":
        return "held", None
    if seen["verdict_at"] is None:
        return "missing", None
    return "already", seen["verdict_at"]


async def undo_target(line_id: int) -> Record | None:
    """The row that did a digest line's work: a released ask's release row, else the line's own."""
    pool = get_pool()
    columns = "SELECT id, status, undo FROM change_record"
    line = await pool.fetchrow(
        f"SELECT id, status, approval_id FROM change_record WHERE id = $1 AND {DIGEST_LINE}",
        line_id,
    )
    if line is None:
        return None
    if line["status"] == "released":
        release = await pool.fetchrow(
            f"{columns} WHERE approval_id = $1 AND id <> $2"
            " AND status IN ('checked', 'done', 'failed', 'interrupted') ORDER BY id DESC LIMIT 1",
            line["approval_id"],
            line_id,
        )
        if release is not None:
            return release
    return await pool.fetchrow(f"{columns} WHERE id = $1", line_id)


async def live_undo(row_id: int) -> Literal["checked", "done"] | None:
    """The status of the checked or done un-file row that links to this row, if there is one."""
    return await get_pool().fetchval(
        "SELECT status FROM change_record WHERE undo_of = $1 AND status IN ('checked', 'done')"
        " LIMIT 1",
        row_id,
    )


async def undone_notes(paths: list[str]) -> dict[str, str]:
    """Each asked inbox path to the version its newest done un-file put back."""
    if not paths:
        return {}
    rows = await get_pool().fetch(
        "SELECT DISTINCT ON (target) target, target_version FROM change_record"
        " WHERE tool = $1 AND status = 'done' AND target = ANY($2::text[])"
        " ORDER BY target, id DESC",
        UNDO_TOOL,
        paths,
    )
    return {row["target"]: row["target_version"] for row in rows}
