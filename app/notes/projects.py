"""The board's active projects, offered to the filer as topics it may start."""

import re

import asyncpg

from app.db import get_pool
from app.notes.filer import TOPIC

_ASIDE = re.compile(r"\s*\([^)]*\)")


def as_topic(title: str) -> str | None:
    name = " ".join(_ASIDE.sub("", title).split())
    return name if TOPIC.fullmatch(name) else None


async def project_topics() -> list[str]:
    try:
        rows = await get_pool().fetch(
            "SELECT title FROM projects WHERE state = 'active' ORDER BY rank NULLS LAST, created_at"
        )
    except (RuntimeError, OSError, asyncpg.PostgresError):
        return []
    names = (as_topic(r["title"]) for r in rows)
    return list(dict.fromkeys(n for n in names if n))
