"""What a new stretch carries (app/agent/carry.py): one stored block, built without a model."""

import asyncio
import json
import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from anthropic.resources.messages import AsyncMessages

from app.agent import carry, client, conversation, idle_sessions, loop, self_sheet, session, writer
from app.agent.client import CACHE_1H, with_message_cache
from app.config import settings
from app.jobs import service
from tests.test_main_conversation import BRIDGE, finished_job, past_the_gap, stored  # noqa: F401

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
CLOCK = "[Tuesday, December 01, 2026 09:00 AM UTC]\n"
HEADING = "## Earlier in this conversation"
SUMMARIES = "### Summaries of earlier parts"
EXCHANGES = "### The last exchanges"
NOTICES = "### Notices since Pryce last spoke"
TIME_FORMAT = "%a %d %b %H:%M"


def row(role: str, content, minute: int, kind: str | None = None) -> dict:
    return {
        "role": role,
        "content": content,
        "kind": kind,
        "timestamp": T0 + timedelta(minutes=minute),
    }


def say(text: str) -> list[dict]:
    return [{"type": "text", "text": text}]


def exchange(n: int, minute: int) -> list[dict]:
    return [row("user", f"user-{n}", minute), row("assistant", say(f"reply-{n}"), minute + 1)]


def stretch(
    rows: list[dict],
    summary: str | None = None,
    closed_by: str | None = "gap",
    last_user_at: datetime | None = None,
    day: int = 0,
) -> carry.PastStretch:
    started = T0 + timedelta(days=day)
    return carry.PastStretch(
        id=uuid.uuid4(),
        started_at=started,
        ended_at=started + timedelta(hours=2),
        summary=summary,
        closed_by=closed_by,
        last_user_at=last_user_at,
        rows=rows,
    )


def stamp(moment: datetime) -> str:
    return moment.strftime(TIME_FORMAT)


def numbers(text: str) -> list[str]:
    return re.findall(r"user-(\d+)", text)


def test_the_last_five_exchanges_are_carried_oldest_first_across_stretches():
    older = stretch([r for n in range(1, 5) for r in exchange(n, n * 10)], day=0)
    newer = stretch([r for n in range(5, 8) for r in exchange(n, n * 10)], day=1)

    out = carry.render([newer, older])

    assert out.startswith(
        f"{HEADING}\nCarried over from before this part of the conversation began. "
        "It is background, not a new message.\n\n"
    )
    assert EXCHANGES in out
    assert numbers(out) == ["3", "4", "5", "6", "7"]
    assert "Pryce: user-3\nSazed: reply-3" in out
    assert SUMMARIES not in out and NOTICES not in out


def test_an_exchange_leaves_out_tool_and_thinking_blocks_and_tool_result_rows():
    rows = [
        row("user", "ask-one", 0),
        row(
            "assistant",
            [
                {"type": "thinking", "thinking": "HIDDEN-THOUGHT", "signature": "sig"},
                {"type": "text", "text": "checking now"},
                {
                    "type": "tool_use",
                    "id": "t1",
                    "name": "HIDDEN-TOOL",
                    "input": {"q": "HIDDEN-INPUT"},
                },
            ],
            1,
        ),
        row("user", [{"type": "tool_result", "tool_use_id": "t1", "content": "HIDDEN-RESULT"}], 2),
        row("assistant", say("found it"), 3),
        row("user", say("ask-two"), 4),
        row("assistant", say("answer-two"), 5),
    ]

    out = carry.render([stretch(rows)])

    for hidden in ("HIDDEN-THOUGHT", "HIDDEN-TOOL", "HIDDEN-INPUT", "HIDDEN-RESULT"):
        assert hidden not in out
    assert out.count("Pryce: ") == 2
    order = ["Pryce: ask-one", "checking now", "found it", "Pryce: ask-two", "answer-two"]
    assert [out.index(part) for part in order] == sorted(out.index(part) for part in order)


def test_the_on_screen_block_is_dropped_and_the_clock_line_kept():
    screen = loop._screen_block(["ON-SCREEN-A", "* ON-SCREEN-B"])
    rows = [row("user", CLOCK + screen + "what is that", 0), row("assistant", say("a card"), 1)]

    out = carry.render([stretch(rows)])

    assert CLOCK in out
    assert "what is that" in out
    assert "On screen" not in out and "ON-SCREEN" not in out


def test_a_side_over_the_limit_is_cut_with_an_ellipsis_and_one_at_the_limit_is_not():
    side = carry.SIDE_CHARS
    rows = [
        row("user", "y" * (side + 300), 0),
        row("assistant", say("a" * (side + 300)), 1),
        row("user", "z" * side, 2),
        row("assistant", say("z" * side), 3),
    ]

    out = carry.render([stretch(rows)])

    assert "Pryce: " + "y" * side + "…" in out
    assert "Sazed: " + "a" * side + "…" in out
    assert "y" * (side + 1) not in out and "a" * (side + 1) not in out
    assert "z" * side in out and "z" * side + "…" not in out


async def test_summaries_come_oldest_first_skip_a_stretch_without_one_and_cover_three_stretches(
    carry_source,
):
    newest = stretch([], day=3)
    middle = stretch([], summary="summary-B", day=2)
    older = stretch([], summary="summary-C", day=1)
    oldest = stretch([], summary="summary-D", day=0)
    carry_source.stretches = [newest, middle, older, oldest]

    out = carry.render(await carry.load_past(uuid.uuid4()))

    assert SUMMARIES in out
    assert out.index("summary-C") < out.index("summary-B")
    assert f"- {stamp(middle.started_at)} to {stamp(middle.ended_at)}: summary-B" in out
    assert "summary-D" not in out
    assert stamp(newest.started_at) not in out


def test_a_stretch_ends_at_its_last_message_not_at_the_rollover_that_closed_it():
    last = row("user", "hi", 40)
    record = {
        "id": uuid.uuid4(),
        "created_at": T0,
        "closed_at": T0 + timedelta(days=2),
        "stretch_summary": None,
        "closed_by": conversation.CLOSED_BY_GAP,
        "last_user_at": last["timestamp"],
    }

    assert carry._past(record, [last]).ended_at == last["timestamp"]
    assert carry._past(record, []).ended_at == record["closed_at"]


def noted_stretch(last_user_at: datetime | None) -> carry.PastStretch:
    rows = [
        *exchange(1, 0),
        row("assistant", say("NOTE-EARLY"), 5, kind="note"),
        *exchange(2, 30),
        row("assistant", say("NOTE-ONE"), 40, kind="note"),
        row("assistant", say("NOTE-TWO"), 50, kind="note"),
    ]
    return stretch(rows, last_user_at=last_user_at)


def test_notices_are_the_notes_written_after_pryce_last_spoke_and_never_exchanges():
    out = carry.render([noted_stretch(T0 + timedelta(minutes=30))])

    exchanges, notices = out.split(NOTICES)
    assert "NOTE-" not in exchanges
    assert "- NOTE-ONE\n- NOTE-TWO" in notices
    assert "NOTE-EARLY" not in out


def test_with_no_last_user_time_every_note_of_the_stretch_is_a_notice():
    out = carry.render([noted_stretch(None)])

    exchanges, notices = out.split(NOTICES)
    assert "NOTE-" not in exchanges
    assert "- NOTE-EARLY\n- NOTE-ONE\n- NOTE-TWO" in notices


def test_after_a_fresh_start_only_the_notices_are_carried():
    previous = noted_stretch(T0 + timedelta(minutes=30))
    fresh = stretch(
        previous.rows,
        summary="summary-X",
        closed_by="fresh",
        last_user_at=previous.last_user_at,
    )
    older = stretch(exchange(9, 0), summary="summary-Y", day=-1)

    out = carry.render([fresh, older])

    assert NOTICES in out and "- NOTE-ONE\n- NOTE-TWO" in out
    assert SUMMARIES not in out and EXCHANGES not in out
    assert "Pryce:" not in out and "summary-" not in out


def test_after_a_fresh_start_with_no_notices_the_carry_is_none():
    fresh = stretch(exchange(1, 0), summary="summary-X", closed_by="fresh")

    assert carry.render([fresh]) is None


def test_nothing_to_carry_is_none():
    assert carry.render([]) is None
    assert carry.render([stretch([])]) is None


async def open_stretch() -> uuid.UUID:
    async with writer.hold(conversation.lease("desk")):
        return await conversation.stretch_for_turn(True)


async def test_a_gap_rollover_stores_the_carry_once_and_a_later_turn_leaves_it(
    stretch_store, carry_source
):
    carry_source.stretches = [stretch(exchange(1, 0))]
    first = await open_stretch()
    assert await stretch_store.carry(first) is None

    past_the_gap(stretch_store, first)
    second = await open_stretch()
    text = await stretch_store.carry(second)
    assert second != first
    assert text.startswith(HEADING) and "Pryce: user-1" in text
    assert carry_source.calls[-1][0] == second
    assert [w for w in stretch_store.carry_writes if w[1] is not None] == [(second, text)]
    calls = list(carry_source.calls)

    assert await open_stretch() == second
    assert await stretch_store.carry(second) == text
    assert carry_source.calls == calls
    assert [w for w in stretch_store.carry_writes if w[1] is not None] == [(second, text)]


@pytest.mark.usefixtures("stored")
@pytest.mark.parametrize("failing", ["building", "storing"])
async def test_a_carry_that_fails_still_opens_the_stretch_and_runs_the_turn(
    stretch_store, carry_source, monkeypatch, caplog, failing
):
    carry_source.stretches = [stretch(exchange(1, 0))]
    old, _ = await loop.run_turn(None, "A")
    past_the_gap(stretch_store, uuid.UUID(old))

    async def down(*args):
        raise RuntimeError("down")

    target = carry_source if failing == "building" else stretch_store
    monkeypatch.setattr(target, "past" if failing == "building" else "set_carry", down)
    with caplog.at_level(logging.WARNING):
        new, answer = await loop.run_turn(None, "B")

    assert answer == "answer B" and new != old
    assert uuid.UUID(new) in stretch_store.rows
    assert await stretch_store.carry(uuid.UUID(new)) is None
    assert any(r.levelno == logging.WARNING for r in caplog.records)


class TurnPool:
    async def fetch(self, sql, *args):
        return []

    async def fetchrow(self, sql, *args):
        return None

    async def execute(self, sql, *args):
        return "OK"


@pytest.fixture
def turn(monkeypatch):
    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(loop, "get_pool", lambda: TurnPool())
    monkeypatch.setattr(loop, "_save_message", noop)
    monkeypatch.setattr(loop, "_generate_session_title", noop)
    monkeypatch.setattr(loop, "load_prompt_memory", AsyncMock(return_value=[]))
    monkeypatch.setattr(loop.self_sheet, "current", AsyncMock(return_value=self_sheet.seed()))
    monkeypatch.setattr(settings, "procedural_memory_enabled", False)


async def prompt_for(sid: uuid.UUID, mode: str = "chat") -> tuple[list, int]:
    messages, system, tools = await loop._setup_turn(TurnPool(), sid, "hello", mode, None, None)
    tail = with_message_cache(messages)[-1]["content"]
    marks = sum("cache_control" in part for part in (*system, *tools, *tail))
    return system, marks


@pytest.mark.parametrize("mode", ["chat", "voice"])
async def test_the_carry_block_follows_the_facts_block_and_takes_its_breakpoint(
    turn, stretch_store, mode
):
    sid = uuid.uuid4()
    await stretch_store.open(sid)
    await stretch_store.set_carry(sid, f"{HEADING}\nTHE CARRY")

    system, marks = await prompt_for(sid, mode)

    assert system[1]["text"].startswith("## Known facts about the user")
    assert "cache_control" not in system[1]
    assert system[2] == {"type": "text", "text": f"{HEADING}\nTHE CARRY", "cache_control": CACHE_1H}
    assert marks == 4
    if mode == "voice":
        assert len(system) == 4 and system[3]["text"].startswith("## Voice mode")
    else:
        assert len(system) == 3


async def test_a_main_stretch_with_no_carry_gets_the_prompt_as_before(turn, stretch_store):
    sid = uuid.uuid4()
    await stretch_store.open(sid)

    system, marks = await prompt_for(sid)

    assert len(system) == 2
    assert system[1]["text"].startswith("## Known facts about the user")
    assert system[1]["cache_control"] == CACHE_1H
    assert marks == 4


class SweepPool:
    """Messages and counts for one stretch; records what _summarise writes."""

    def __init__(self, sid: uuid.UUID, count: int) -> None:
        self.sid, self.count = sid, count
        self.writes: list[tuple[str, tuple]] = []

    async def fetchrow(self, sql, *args):
        return {"id": self.sid}

    async def fetch(self, sql, *args):
        return [
            {
                "role": "user" if i % 2 == 0 else "assistant",
                "content": json.dumps(f"message {i}"),
                "timestamp": T0 + timedelta(minutes=i),
                "kind": None,
            }
            for i in range(self.count)
        ]

    async def fetchval(self, sql, *args):
        return self.count

    async def execute(self, sql, *args):
        self.writes.append((" ".join(sql.split()), args))
        return "OK"


def test_the_migration_adds_the_carry_columns_and_can_run_twice():
    path = Path(__file__).parent.parent / "app" / "migrations" / "049_stretch_carry.sql"
    sql = " ".join(re.sub(r"--[^\n]*", "", path.read_text(encoding="utf-8")).split())
    for statement in (
        "ALTER TABLE sessions ADD COLUMN IF NOT EXISTS carry TEXT;",
        "ALTER TABLE sessions ADD COLUMN IF NOT EXISTS stretch_summary TEXT;",
        "ALTER TABLE sessions ADD COLUMN IF NOT EXISTS summarized_count INTEGER;",
        "ALTER TABLE messages ADD COLUMN IF NOT EXISTS kind TEXT;",
    ):
        assert statement in sql


async def test_the_summary_query_takes_quiet_or_closed_stretches_with_new_rows_oldest_first(
    monkeypatch,
):
    seen: list[tuple[str, tuple]] = []

    class QueryPool:
        async def fetch(self, sql, *args):
            seen.append((" ".join(sql.split()), args))
            return []

    monkeypatch.setattr(idle_sessions, "get_pool", lambda: QueryPool())
    await idle_sessions._due_summaries()

    sql, args = seen[0]
    assert "WHERE s.conversation = 'main'" in sql
    assert "COUNT(*) >= 2" in sql
    assert "COUNT(*) IS DISTINCT FROM s.summarized_count" in sql
    assert "(s.closed_at IS NOT NULL OR MAX(m.timestamp) < NOW()" in sql
    assert "ORDER BY s.created_at LIMIT" in sql
    assert "processed_at" not in sql
    assert carry.SUMMARY_QUIET_MINUTES == 20
    assert carry.SUMMARY_QUIET_MINUTES in args and idle_sessions.BATCH_SIZE in args


async def test_summarising_a_stretch_stores_the_summary_and_the_row_count_not_processed_at(
    monkeypatch,
):
    sid = uuid.uuid4()
    pool = SweepPool(sid, 4)
    prompts: list[str] = []

    class Messages:
        async def create(self, **kwargs):
            prompts.append(kwargs["messages"][0]["content"])
            return SimpleNamespace(content=[SimpleNamespace(text=" THE SUMMARY ")], usage=None)

    monkeypatch.setattr(idle_sessions, "get_pool", lambda: pool)
    monkeypatch.setattr(loop, "get_pool", lambda: pool)
    monkeypatch.setattr(session, "get_client", lambda: SimpleNamespace(messages=Messages()))
    monkeypatch.setattr(settings, "llm_cost_tracking", False)

    await idle_sessions._summarise({"id": sid})

    stored_rows = [w for w in pool.writes if "stretch_summary" in w[0]]
    assert len(stored_rows) == 1
    sql, args = stored_rows[0]
    assert "summarized_count" in sql
    assert "THE SUMMARY" in args and 4 in args
    assert all("processed_at" not in w[0] for w in pool.writes)
    assert prompts and session.KB_SUMMARY_REACH_RULE in prompts[0]


async def test_each_tick_summarises_before_processing_and_a_failure_waits_for_the_next_tick(
    monkeypatch,
):
    order: list[str] = []
    first, second = {"id": "one"}, {"id": "two"}

    async def due_summaries():
        order.append("due summaries")
        return [first, second]

    async def summarise(row):
        order.append(f"summarise {row['id']}")
        if row is first:
            raise RuntimeError("model down")

    async def due_sessions():
        order.append("due sessions")
        return []

    async def one_tick(seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(idle_sessions, "_due_summaries", due_summaries)
    monkeypatch.setattr(idle_sessions, "_summarise", summarise)
    monkeypatch.setattr(idle_sessions, "_due_sessions", due_sessions)
    monkeypatch.setattr(idle_sessions.asyncio, "sleep", one_tick)

    with pytest.raises(asyncio.CancelledError):
        await idle_sessions._loop()

    assert order == ["due summaries", "summarise one", "summarise two", "due sessions"]


async def test_the_stretch_summary_prompt_is_the_session_prompt_plus_the_reach_rule(monkeypatch):
    seen = {}

    class Messages:
        async def create(self, **kwargs):
            seen.update(kwargs)
            return SimpleNamespace(content=[SimpleNamespace(text="short")], usage=None)

    monkeypatch.setattr(session, "get_client", lambda: SimpleNamespace(messages=Messages()))
    monkeypatch.setattr(settings, "llm_cost_tracking", False)

    out = await session.summarize_stretch([{"role": "user", "content": "hi"}])

    assert out == "short"
    prompt = seen["messages"][0]["content"]
    assert "Summarize this conversation in 1-3 paragraphs." in prompt
    assert session.KB_SUMMARY_REACH_RULE in prompt
    assert seen["model"] == settings.haiku_model and seen["max_tokens"] == 512


@pytest.mark.parametrize("in_main", [True, False])
async def test_a_job_note_is_written_with_kind_note(stretch_store, monkeypatch, in_main):
    seen: list[tuple[str, tuple]] = []

    class NotePool:
        async def execute(self, sql, *args):
            seen.append((" ".join(sql.split()), args))

    monkeypatch.setattr(service, "get_pool", lambda: NotePool())
    if in_main:
        sid = uuid.uuid4()
        await stretch_store.open(sid)
    else:
        sid = BRIDGE

    await service._post_to_session(finished_job(str(sid)))

    sql, args = seen[0]
    assert "INSERT INTO messages" in sql and "kind" in sql
    assert "'note'" in sql or "note" in args


async def test_opening_a_stretch_never_calls_a_model(stretch_store, carry_source, monkeypatch):
    carry_source.stretches = [stretch(exchange(1, 0))]
    first = await open_stretch()
    past_the_gap(stretch_store, first)
    calls: list[str] = []

    def model(*args, **kwargs):
        calls.append("model")
        raise RuntimeError("no model while opening")

    monkeypatch.setattr(AsyncMessages, "create", model)
    monkeypatch.setattr(AsyncMessages, "stream", model)
    for module in (client, loop, session):
        monkeypatch.setattr(module, "get_client", model)

    second = await open_stretch()

    assert second != first
    assert await stretch_store.carry(second) is not None
    assert calls == []
