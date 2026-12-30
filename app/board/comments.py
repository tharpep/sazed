"""Comments pinned to a project's boxes and steps (migration 065): post, change, answer, read."""

import json
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from asyncpg import Connection

from app.db import get_pool

CLOSED_DAYS = 30

SAZED_TRIES = ("sazed", "sazed again")
PICK_ANSWERED = "null"

_SELECT = "SELECT c.*, p.slug FROM project_comments c JOIN projects p ON p.id = c.project_id "
_NEWEST = " ORDER BY c.created_at DESC, c.id"
_FOR_CLAUDE = (
    "c.project_id = $1 AND c.reader = 'claude' AND c.state IN ('kept', 'reading') "
    "AND c.closed_at IS NULL"
)


class CommentError(ValueError):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def _view(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "project": row["slug"],
        "on": {"kind": row["on_kind"], "id": row["on_id"], "name": row["on_name"]},
        "text": row["text"],
        "reader": row["reader"],
        "state": row["state"],
        "answer": row["answer"],
        "choices": json.loads(row["choices"]) if row["choices"] else None,
        "picked": row["picked"],
        "changes": [
            {key: value for key, value in change.items() if key != "step"}
            for change in json.loads(row["changes"])
        ],
        "press": row["press"],
        "by": None if row["taken_by"] in SAZED_TRIES else row["taken_by"],
        "undone": row["undone_at"] is not None,
        "closed": row["closed_at"] is not None,
        "at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _waiting(reader: str) -> str:
    """The state of a comment its reader has not read yet."""
    return "kept" if reader == "claude" else "sent"


def no_question(row: Mapping[str, Any]) -> str | None:
    """`choices` for an answer that asks nothing, which still says a pick was answered."""
    return None if row["picked"] is None else PICK_ANSWERED


def pick_unanswered(row: Mapping[str, Any]) -> bool:
    return row["picked"] is not None and row["choices"] != PICK_ANSWERED


def _woken(view: dict[str, Any]) -> dict[str, Any]:
    """The view, with Sazed woken when the comment now waits for it."""
    from app.board import comment_answers

    if view["state"] == "sent" and not view["closed"]:
        comment_answers.answer_soon()
    return view


async def _project_id(slug: str) -> uuid.UUID:
    pid = await get_pool().fetchval("SELECT id FROM projects WHERE slug = $1", slug)
    if pid is None:
        raise CommentError(f"no project {slug!r}", 404)
    return pid


async def locked(conn: Connection, comment_id: uuid.UUID) -> Mapping[str, Any]:
    row = await conn.fetchrow(_SELECT + "WHERE c.id = $1 FOR UPDATE OF c", comment_id)
    if row is None:
        raise CommentError(f"no comment {comment_id}", 404)
    return row


async def save(conn: Connection, comment_id: uuid.UUID, fields: dict[str, Any]) -> dict[str, Any]:
    """Write these columns, named by the caller's code and never by a request."""
    if fields:
        sets = [f"{column} = ${n}" for n, column in enumerate(fields, start=2)]
        await conn.execute(
            f"UPDATE project_comments SET {', '.join(sets)}, updated_at = NOW() WHERE id = $1",
            comment_id,
            *fields.values(),
        )
    return _view(await conn.fetchrow(_SELECT + "WHERE c.id = $1", comment_id))


async def list_comments(slug: str) -> list[dict[str, Any]]:
    """The open comments and those closed in the last CLOSED_DAYS days, newest first."""
    pid = await _project_id(slug)
    rows = await get_pool().fetch(
        _SELECT + "WHERE c.project_id = $1 AND (c.closed_at IS NULL "
        "OR c.closed_at > NOW() - make_interval(days => $2))" + _NEWEST,
        pid,
        CLOSED_DAYS,
    )
    return [_view(r) for r in rows]


async def post(
    slug: str, *, on: Mapping[str, str], text: str, reader: str, id: uuid.UUID | None = None
) -> dict[str, Any]:
    """Store a comment, or give back the one already stored under the sender's `id`."""
    if on["kind"] == "project" and on["id"] != slug:
        raise CommentError("a comment on the project takes the project's slug as its id", 422)
    pid = await _project_id(slug)
    comment_id = id or uuid.uuid4()
    await get_pool().execute(
        """
        INSERT INTO project_comments (id, project_id, on_kind, on_id, on_name, text, reader, state)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8) ON CONFLICT (id) DO NOTHING
        """,
        comment_id,
        pid,
        on["kind"],
        on["id"],
        on["name"],
        text,
        reader,
        _waiting(reader),
    )
    row = await get_pool().fetchrow(
        _SELECT + "WHERE c.id = $1 AND c.project_id = $2", comment_id, pid
    )
    if row is None:
        raise CommentError("that id belongs to a comment on another project")
    return _woken(_view(row))


async def change(
    comment_id: uuid.UUID,
    *,
    closed: bool | None = None,
    picked: str | None = None,
    reader: str | None = None,
    text: str | None = None,
) -> dict[str, Any]:
    """Pryce's side: all of the change is made, or a CommentError says why none of it is."""
    async with get_pool().acquire() as conn, conn.transaction():
        row = await locked(conn, comment_id)
        edits = reader is not None or picked is not None or text is not None
        if edits and row["closed_at"] is not None and closed is not False:
            raise CommentError("the comment is closed")
        if reader and row["state"] in ("reading", "working"):
            raise CommentError(f"{row['reader']} is {row['state']} this comment")
        if picked is not None and row["state"] != "asks":
            raise CommentError("the comment is not asking anything")
        if text is not None and row["state"] not in ("sent", "kept"):
            raise CommentError("the words can only change before the comment is read")

        fields: dict[str, Any] = {}
        if closed is not None:
            fields["closed_at"] = (row["closed_at"] or datetime.now(UTC)) if closed else None
        if text is not None:
            fields["text"] = text
        if picked is not None:
            fields["picked"] = picked
        if reader:
            fields["reader"] = reader
        if reader or picked is not None:
            fields |= {"state": _waiting(reader or row["reader"]), "taken_by": None}
        if closed and row["reader"] == "sazed" and row["state"] in ("reading", "working"):
            stands = row["answer"] is not None and not pick_unanswered(row)
            fields |= {"state": "done" if stands else "sent", "taken_by": None}
        view = await save(conn, comment_id, fields)
    return _woken(view)


async def answer(
    comment_id: uuid.UUID,
    *,
    by: str,
    answer: str,
    state: str,
    choices: list[str] | None = None,
    press: str | None = None,
) -> dict[str, Any]:
    """The agent's side, for an open comment that is Claude's to read."""
    async with get_pool().acquire() as conn, conn.transaction():
        row = await locked(conn, comment_id)
        if row["reader"] != "claude":
            raise CommentError("the comment is for Sazed to answer")
        if row["closed_at"] is not None:
            raise CommentError("the comment is closed")
        if row["state"] == "kept" and row["picked"] is not None:
            raise CommentError(f"Pryce answered {row['picked']!r} since; read the comment again")
        fields = {
            "taken_by": by,
            "answer": answer,
            "state": state,
            "choices": json.dumps(choices or []) if state == "asks" else no_question(row),
            "press": press,
        }
        if state == "asks":
            fields["picked"] = None
        return await save(conn, comment_id, fields)


async def open_for_claude(
    project_id: uuid.UUID, taken_by: str | None = None
) -> list[dict[str, Any]]:
    """Claude's open comments, newest first; with `taken_by` the unread ones become its reading."""
    if taken_by is None:
        rows = await get_pool().fetch(_SELECT + "WHERE " + _FOR_CLAUDE + _NEWEST, project_id)
    else:
        rows = await get_pool().fetch(
            f"""
            WITH given AS (
                UPDATE project_comments c SET
                    state = 'reading',
                    taken_by = CASE WHEN c.state = 'kept' THEN $2 ELSE c.taken_by END,
                    updated_at = CASE WHEN c.state = 'kept' THEN NOW() ELSE c.updated_at END
                WHERE {_FOR_CLAUDE}
                RETURNING c.*
            )
            SELECT c.*, p.slug FROM given c JOIN projects p ON p.id = c.project_id{_NEWEST}
            """,
            project_id,
            taken_by,
        )
    return [_view(r) for r in rows]
