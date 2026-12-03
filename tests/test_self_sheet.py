import json
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.agent import loop, self_sheet, tools
from app.agent.self_sheet import SelfSheet, SheetError
from app.config import settings

WORK_RULES = (
    "- Always use tools to get real data. Never answer from assumption when a tool can verify.\n",
    "- When a tool fails, say so clearly and suggest what to try instead.\n",
    "- When the user asks you to remember something, call memory_update immediately.\n",
    "- The user can always see what tools you use, so skip action telegraphing.\n",
)


class FakeDB:
    """An in-memory stand-in for the two tables, enough for the SQL self_sheet sends."""

    def __init__(self, row=None, fail=False):
        self.row = row
        self.versions: list[dict] = []
        self.fail = fail
        self.reads = 0

    def _check(self):
        if self.fail:
            raise ConnectionError("db down")

    async def fetchval(self, sql, *args):
        self._check()
        if sql.startswith("SELECT version FROM self_sheet"):
            return self.row["version"] if self.row else None
        if sql.startswith("INSERT INTO self_sheet "):
            if self.row:
                return None
            self.row = {"sheet": args[0], "version": 1, "updated_by": args[1], "updated_at": 0}
            return 1
        if sql.startswith("UPDATE self_sheet"):
            new, version, author, expected = args
            if self.row["version"] != expected:
                return None
            self.row = {"sheet": new, "version": version, "updated_by": author, "updated_at": 0}
            return version
        raise AssertionError(sql)

    async def fetchrow(self, sql, *args):
        self._check()
        self.reads += 1
        return dict(self.row) if self.row else None

    async def fetch(self, sql, *args):
        self._check()
        return sorted(self.versions, key=lambda v: -v["version"])

    async def execute(self, sql, *args):
        self._check()
        assert sql.startswith("INSERT INTO self_sheet_versions")
        version, author, reason, sheet = (1, *args) if len(args) == 3 else args
        self.versions.append(
            {"version": version, "author": author, "reason": reason, "sheet": sheet, "at": 0}
        )

    @asynccontextmanager
    async def transaction(self):
        yield

    @asynccontextmanager
    async def acquire(self):
        self._check()
        yield self


@pytest.fixture
def db(monkeypatch):
    fake = FakeDB()
    monkeypatch.setattr(self_sheet, "get_pool", lambda: fake)
    monkeypatch.setattr(self_sheet, "_cached", None)
    return fake


@pytest.fixture
def no_memory(monkeypatch):
    monkeypatch.setattr(loop, "load_prompt_memory", AsyncMock(return_value=[]))
    monkeypatch.setattr(settings, "procedural_memory_enabled", False)


def test_render_is_byte_identical_across_two_loads():
    assert self_sheet.render(self_sheet.seed()) == self_sheet.render(self_sheet.seed())


def test_render_ignores_stored_key_order_and_whitespace():
    raw = json.loads(self_sheet.SEED_PATH.read_text(encoding="utf-8"))
    shuffled = dict(reversed(list(raw.items())))
    shuffled["identity"] = "  " + raw["identity"].replace(" ", "\n  ") + "\n"
    assert self_sheet.render(SelfSheet.model_validate(shuffled)) == self_sheet.render(
        self_sheet.seed()
    )


def test_render_keeps_examples_in_stored_order():
    sheet = self_sheet.seed()
    text = self_sheet.render(sheet)
    positions = [text.index(ex.reply) for ex in sheet.examples]
    assert positions == sorted(positions)


def test_render_carries_no_version_author_or_time():
    text = self_sheet.render(self_sheet.seed())
    assert self_sheet.SEED_AUTHOR not in text.split()
    assert "version" not in text.lower()


def test_seed_examples_name_only_real_tools():
    known = {t.name for t in tools.TOOLS}
    named = {name for ex in self_sheet.seed().examples for name in ex.after}
    assert named <= known


def test_a_surface_must_name_a_size():
    raw = json.loads(self_sheet.SEED_PATH.read_text(encoding="utf-8"))
    raw["surfaces"]["voice"] = "whisper"
    with pytest.raises(ValidationError):
        SelfSheet.model_validate(raw)


def test_voice_size_comes_from_the_sheet():
    size = self_sheet.voice_size(self_sheet.seed())
    assert (size.name, size.words) == ("brief", 35)


async def test_base_block_is_the_same_for_chat_and_voice(db, no_memory):
    chat = await loop._build_system_prompt("chat", "a")
    voice = await loop._build_system_prompt("voice", "b")
    assert chat[0] == voice[0]
    assert self_sheet.render(self_sheet.seed()) in chat[0]["text"]
    assert sum("cache_control" in b for b in voice) == 2


async def test_voice_block_takes_its_size_from_the_sheet(db, no_memory):
    voice = await loop._build_system_prompt("voice", "b")
    assert "Reply size: brief, at most 35 words" in voice[-1]["text"]


async def test_every_work_rule_in_behavior_is_still_there(db, no_memory):
    text = (await loop._build_system_prompt("chat", "a"))[0]["text"]
    for line in WORK_RULES:
        assert line in text
    assert loop.SHEET_LINES in text


def test_base_block_keeps_every_work_rule_tool_guidance_and_security_line():
    """Without the sheet and its two lines, the base block is main's, byte for byte."""
    pinned = Path(__file__).parent / "fixtures" / "base_prompt_work_rules.txt"
    text = (
        loop.base_text("")
        .replace("\n\n\n\n", "\n\n", 1)
        .replace(loop.SHEET_LINES, "")
        .replace(loop._REACH, "{reach}")
    )
    assert text == pinned.read_text(encoding="utf-8")


VOICE_RULES = (
    "- Write strictly for the ear: use natural contractions (it's, you'll, don't) "
    "and phonetic numbers (twenty dollars, not $20).\n",
    "- Zero markdown, bullet points, asterisks, URLs, emoji, or headers.\n",
    "- After using a tool, summarize the result in plain spoken speech — "
    "do not repeat raw data, dates in ISO format, or structured output.\n",
    "- The user can see any card you show. Give only the headline in one or two "
    "short sentences, and never read out a list the card already shows.\n",
    '- When the user says "that", "this one" or "it", resolve it against the '
    '[On screen] lines in their message, preferring the line that starts with "* " '
    "(the item they tapped).",
)


async def test_voice_block_keeps_every_voice_work_rule(db, no_memory):
    text = (await loop._build_system_prompt("voice", "b"))[-1]["text"]
    for rule in VOICE_RULES:
        assert rule in text


async def test_seed_loads_when_the_table_is_empty(db):
    sheet = await self_sheet.current()
    assert sheet == self_sheet.seed()
    assert db.row["version"] == 1
    assert [(v["version"], v["author"]) for v in db.versions] == [(1, self_sheet.SEED_AUTHOR)]


async def test_a_failed_read_falls_back_to_the_seed(db):
    db.fail = True
    assert await self_sheet.current() == self_sheet.seed()


async def test_a_failed_read_keeps_the_last_copy_read(db):
    await self_sheet.current()
    raw = json.loads(db.row["sheet"])
    raw["identity"] = "Saved after the seed."
    db.row = {**db.row, "sheet": json.dumps(raw), "version": 2}
    assert (await self_sheet.current()).identity == "Saved after the seed."
    db.fail = True
    assert (await self_sheet.current()).identity == "Saved after the seed."


async def test_the_cached_copy_rereads_when_another_instance_saved(db):
    await self_sheet.current()
    reads = db.reads
    await self_sheet.current()
    assert db.reads == reads
    raw = json.loads(db.row["sheet"])
    raw["identity"] = "You are Sazed."
    db.row = {**db.row, "sheet": json.dumps(raw), "version": 2}
    assert (await self_sheet.current()).identity == "You are Sazed."


def _edited() -> dict:
    raw = json.loads(self_sheet.SEED_PATH.read_text(encoding="utf-8"))
    raw["writing"] = [*raw["writing"], "Keep it short."]
    return raw


async def test_save_writes_a_version_row(db):
    await self_sheet.current()
    saved = await self_sheet.save(_edited(), author="pryce", reason="shorter", expected_version=1)
    assert saved["version"] == 2
    assert saved["sheet"].writing[-1] == "Keep it short."
    assert [(v["version"], v["author"], v["reason"]) for v in db.versions][-1] == (
        2,
        "pryce",
        "shorter",
    )


async def test_a_stale_version_conflicts(db):
    await self_sheet.current()
    with pytest.raises(SheetError) as err:
        await self_sheet.save(_edited(), author="pryce", reason="x", expected_version=0)
    assert err.value.status == 409
    assert len(db.versions) == 1


async def test_a_save_that_changes_nothing_is_refused(db):
    await self_sheet.current()
    raw = json.loads(self_sheet.SEED_PATH.read_text(encoding="utf-8"))
    raw["identity"] += "  "
    with pytest.raises(SheetError) as err:
        await self_sheet.save(raw, author="pryce", reason="x", expected_version=1)
    assert err.value.status == 422
