"""Sazed's self sheet (migration 042): the character that words every reply, history per save."""

import json
import logging
from pathlib import Path
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from app.db import get_pool

logger = logging.getLogger(__name__)

SEED_PATH = Path(__file__).with_name("self_sheet_seed.json")
SEED_AUTHOR = "seed"
SEED_REASON = "seeded from app/agent/self_sheet_seed.json"


class SheetError(Exception):
    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


def _one_line(text: str) -> str:
    # Saves from the console or an agent would otherwise differ by stray spaces or line breaks,
    # and any byte that moves in the rendered sheet rewrites the prompt cache.
    return " ".join(text.split())


Text = Annotated[str, AfterValidator(_one_line)]
Line = Annotated[str, AfterValidator(_one_line), Field(min_length=1)]


class Size(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    name: Line
    words: int = Field(gt=0)
    use: Line


class Surfaces(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    chat: Line
    voice: Line
    push: Line


class Example(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    situation: Text = ""
    user: Text = ""
    after: tuple[Line, ...] = ()
    reply: Line


class SelfSheet(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    identity: Line
    writing: tuple[Line, ...]
    do: tuple[Line, ...]
    sizes: tuple[Size, ...] = Field(min_length=1)
    surfaces: Surfaces
    examples: tuple[Example, ...]

    @model_validator(mode="after")
    def _surfaces_name_sizes(self) -> "SelfSheet":
        names = [s.name for s in self.sizes]
        if len(set(names)) != len(names):
            raise ValueError("size names must be unique")
        for surface in ("chat", "voice", "push"):
            if getattr(self.surfaces, surface) not in names:
                raise ValueError(f"surfaces.{surface} names no size")
        return self


def seed() -> SelfSheet:
    return SelfSheet.model_validate_json(SEED_PATH.read_text(encoding="utf-8"))


def size_for(sheet: SelfSheet, surface: str) -> Size:
    name = getattr(sheet.surfaces, surface)
    return next(s for s in sheet.sizes if s.name == name)


def voice_size(sheet: SelfSheet) -> Size:
    return size_for(sheet, "voice")


def _quoted(text: str) -> str:
    return f'"{text}"'


def render(sheet: SelfSheet) -> str:
    """The sheet as prompt text; the same for every mode, and no version, author or time."""
    lines = ["## Self sheet", sheet.identity, "", "How your words are written:"]
    lines += [f"- {line}" for line in sheet.writing]
    lines += ["", "What you do:"]
    lines += [f"- {line}" for line in sheet.do]
    lines += ["", "Reply sizes:"]
    lines += [f"- {s.name}: at most {s.words} words. For {s.use}." for s in sheet.sizes]
    lines.append(
        f"Default size: chat {sheet.surfaces.chat}, voice {sheet.surfaces.voice}, "
        f"push {sheet.surfaces.push}."
    )
    lines += [
        "",
        "Example exchanges. They show the voice only: every fact in them is made up. "
        '"after" names the tools a real reply would take its facts from.',
    ]
    for ex in sheet.examples:
        lines.append("")
        if ex.situation:
            lines.append(f"({ex.situation})")
        if ex.user:
            lines.append(f"Pryce: {_quoted(ex.user)}")
        after = f" (after {', '.join(ex.after)})" if ex.after else ""
        lines.append(f"Sazed{after}: {_quoted(ex.reply)}")
    return "\n".join(lines)


def _dump(sheet: SelfSheet) -> str:
    return sheet.model_dump_json()


def _parse(value: Any) -> SelfSheet:
    return SelfSheet.model_validate(json.loads(value) if isinstance(value, str) else value)


async def _seed_if_empty(conn) -> None:
    """Two instances may race here; the primary key lets only one insert, and only that one
    writes the history row."""
    sheet = seed()
    async with conn.transaction():
        inserted = await conn.fetchval(
            "INSERT INTO self_sheet (id, sheet, version, updated_by) VALUES (1, $1::jsonb, 1, $2) "
            "ON CONFLICT (id) DO NOTHING RETURNING version",
            _dump(sheet),
            SEED_AUTHOR,
        )
        if inserted is not None:
            await conn.execute(
                "INSERT INTO self_sheet_versions (version, author, reason, sheet) "
                "VALUES (1, $1, $2, $3::jsonb) ON CONFLICT (version) DO NOTHING",
                SEED_AUTHOR,
                SEED_REASON,
                _dump(sheet),
            )


async def fetch() -> dict[str, Any]:
    """The stored row, seeding the table first when it is empty."""
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow("SELECT sheet, version, updated_by, updated_at FROM self_sheet")
        if row is None:
            await _seed_if_empty(conn)
            row = await conn.fetchrow(
                "SELECT sheet, version, updated_by, updated_at FROM self_sheet"
            )
    return {**dict(row), "sheet": _parse(row["sheet"])}


_cached: tuple[int, SelfSheet] | None = None


async def _stored() -> SelfSheet:
    global _cached
    version = await get_pool().fetchval("SELECT version FROM self_sheet")
    # Another instance may have saved since this one cached, so the cached copy is only good
    # while the stored version still matches it.
    if _cached is not None and version is not None and _cached[0] == version:
        return _cached[1]
    row = await fetch()
    _cached = (row["version"], row["sheet"])
    return row["sheet"]


async def current() -> SelfSheet:
    """The sheet for this turn. A failed read uses the last copy read, else the seed, so a turn
    never fails on it."""
    try:
        return await _stored()
    except Exception:
        # The last copy read keeps a saved sheet through a brief outage, and keeps the cached
        # base block from being rewritten twice (to the seed and back).
        fallback = "the last copy read" if _cached is not None else "the seed file"
        logger.warning("self sheet read failed; using %s", fallback, exc_info=True)
        return _cached[1] if _cached is not None else seed()


async def history() -> list[dict[str, Any]]:
    rows = await get_pool().fetch(
        "SELECT version, author, reason, at, sheet FROM self_sheet_versions ORDER BY version DESC"
    )
    return [{**dict(r), "sheet": _parse(r["sheet"])} for r in rows]


async def save(
    sheet: SelfSheet | dict[str, Any], *, author: str, reason: str, expected_version: int
) -> dict[str, Any]:
    """Replace the sheet; refuses a stale base (409), a no-op (422) and a blank author or reason."""
    if not author.strip() or not reason.strip():
        raise SheetError("a save names its author and reason", 422)
    new = sheet if isinstance(sheet, SelfSheet) else SelfSheet.model_validate(sheet)
    current_row = await fetch()
    if current_row["version"] != expected_version:
        raise SheetError(
            f"the sheet moved to v{current_row['version']} since you read v{expected_version}; "
            "read it again and reapply your change",
            409,
        )
    if current_row["sheet"] == new:
        raise SheetError("nothing changed", 422)
    version = expected_version + 1
    async with get_pool().acquire() as conn, conn.transaction():
        done = await conn.fetchval(
            "UPDATE self_sheet SET sheet = $1::jsonb, version = $2, updated_by = $3, "
            "updated_at = NOW() WHERE id = 1 AND version = $4 RETURNING version",
            _dump(new),
            version,
            author,
            expected_version,
        )
        if done is None:
            raise SheetError("another save landed first; read it again", 409)
        await conn.execute(
            "INSERT INTO self_sheet_versions (version, author, reason, sheet) "
            "VALUES ($1, $2, $3, $4::jsonb)",
            version,
            author,
            reason,
            _dump(new),
        )
    return await fetch()
