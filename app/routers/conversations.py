"""Conversation history endpoints."""

import json
import logging
import uuid
from datetime import timezone

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.agent import conversation, writer
from app.agent.loop import get_session, list_sessions
from app.agent.session import mark_processed, process_session
from app.agent.ui_blocks import attach_ui_blocks
from app.db import get_pool

logger = logging.getLogger(__name__)

router = APIRouter()


def _to_utc(ts):
    return ts.astimezone(timezone.utc) if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


@router.get("")
async def list_conversations(
    type: str | None = Query(
        default="chat",
        description="Filter by session_type. Pass 'all' to return every type.",
    ),
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(
        default=None, description="Opaque cursor from a previous response's next_cursor."
    ),
):
    session_type = None if type == "all" else type
    try:
        sessions, next_cursor = await list_sessions(
            session_type=session_type, limit=limit, cursor=cursor
        )
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"conversations": sessions, "next_cursor": next_cursor}


@router.get("/current")
async def get_current_conversation():
    stretch = await conversation.current()
    if stretch["session_id"] is None:
        return {**stretch, "messages": []}
    messages = await get_session(stretch["session_id"]) or []
    return {**stretch, "messages": attach_ui_blocks(messages)}


class FreshRequest(BaseModel):
    device: str | None = Field(None, min_length=1, max_length=100)


@router.post("/fresh")
async def fresh_start(body: FreshRequest | None = None):
    try:
        closed = await conversation.fresh_start(body.device if body else None)
    except writer.ConversationBusy:
        raise HTTPException(409, "Another reply is still running. Try again in a moment.")
    return {"session_id": str(closed) if closed else None}


@router.get("/{session_id}")
async def get_conversation(session_id: str):
    messages = await get_session(session_id)
    if messages is None:
        raise HTTPException(404, "Session not found")
    return {
        "session_id": session_id,
        "messages": attach_ui_blocks(messages),
        "message_count": len(messages),
    }


@router.post("/{session_id}/process")
async def trigger_process_session(session_id: str):
    messages = await get_session(session_id)
    if messages is None:
        raise HTTPException(404, "Session not found")
    if not messages:
        raise HTTPException(400, "Session has no messages to process")

    row = await get_pool().fetchrow(
        "SELECT session_type FROM sessions WHERE id = $1", uuid.UUID(session_id)
    )
    session_type = (row["session_type"] if row else None) or "chat"

    result = await process_session(session_id, messages, session_type=session_type)
    await mark_processed(session_id)
    return result


@router.post("/archive")
async def archive_sessions(
    older_than_days: int = Query(default=30, ge=1, description="Archive sessions with no activity in this many days"),
):
    """Move old sessions and their messages to archive tables in a single transaction.

    Only chat-type sessions are archived here — think/automation sessions have their
    own lifecycle and are excluded so this job doesn't sweep them up.

    Deleting from sessions cascades to messages automatically, so the live
    tables stay lean while all data is preserved in archived_sessions and
    archived_messages.
    """
    pool = get_pool()

    async with pool.acquire() as conn:
        async with conn.transaction():
            # Identify sessions to archive
            session_rows = await conn.fetch(
                """
                SELECT id, created_at, last_activity, processed_at FROM sessions
                WHERE last_activity < NOW() - ($1 || ' days')::INTERVAL
                AND session_type = 'chat'
                """,
                str(older_than_days),
            )

            if not session_rows:
                return {"sessions_archived": 0, "messages_archived": 0}

            session_ids = [r["id"] for r in session_rows]
            session_timestamps = {r["id"]: r["last_activity"] for r in session_rows}
            session_created = {r["id"]: r["created_at"] for r in session_rows}
            # The idle sweep already processed these; a second pass would add a duplicate
            # KB summary and procedure proposal.
            already_processed = {r["id"] for r in session_rows if r["processed_at"] is not None}

            # Copy sessions to archive
            await conn.execute(
                """
                INSERT INTO archived_sessions
                    (id, created_at, last_activity, message_count, processed_at,
                     summary_kb_id, context_summary, summarized_through, session_type)
                SELECT id, created_at, last_activity, message_count, processed_at,
                       summary_kb_id, context_summary, summarized_through, session_type
                FROM sessions
                WHERE id = ANY($1)
                ON CONFLICT (id) DO NOTHING
                """,
                session_ids,
            )

            # Copy messages to archive
            result = await conn.fetchrow(
                """
                WITH moved AS (
                    INSERT INTO archived_messages (id, session_id, role, content, timestamp)
                    SELECT id, session_id, role, content, timestamp
                    FROM messages
                    WHERE session_id = ANY($1)
                    ON CONFLICT (id) DO NOTHING
                    RETURNING 1
                )
                SELECT COUNT(*) AS count FROM moved
                """,
                session_ids,
            )
            messages_archived = result["count"]

            # Delete from live sessions — cascades to messages automatically
            await conn.execute(
                "DELETE FROM sessions WHERE id = ANY($1)",
                session_ids,
            )

    # Process each archived session sequentially — write summary to Drive and sync KB.
    # Runs outside the transaction so a Drive failure never rolls back the DB archive.
    kb_succeeded = 0
    kb_failed = 0
    kb_errors: list[str] = []
    for sid in session_ids:
        if sid in already_processed:
            continue
        async with pool.acquire() as conn:
            msg_rows = await conn.fetch(
                "SELECT role, content FROM archived_messages WHERE session_id = $1 ORDER BY timestamp ASC",
                sid,
            )
        messages = [{"role": r["role"], "content": json.loads(r["content"])} for r in msg_rows]

        session_dt = _to_utc(session_timestamps[sid])
        created_at = session_created.get(sid)
        session_start = _to_utc(created_at) if created_at else None
        try:
            result = await process_session(
                sid, messages, session_dt=session_dt, session_start=session_start,
                session_type="chat",
            )
            if result.get("kb_ingested"):
                kb_succeeded += 1
            elif result.get("kb_error"):
                kb_failed += 1
                kb_errors.append(f"{sid}: {result['kb_error']}")
        except Exception as e:
            kb_failed += 1
            kb_errors.append(f"{sid}: {e}")
            logger.exception(f"process_session failed for archived session {sid}")

    response: dict = {
        "sessions_archived": len(session_ids),
        "messages_archived": messages_archived,
        "kb_summaries_written": kb_succeeded,
    }
    if kb_failed:
        response["kb_failures"] = kb_failed
        response["kb_errors"] = kb_errors
    return response
