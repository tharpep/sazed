"""Starting a list from saved links of one kind: when it happens, what it takes and its undo."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import anthropic
import httpx
import pytest

from app.abilities import classification
from app.abilities.undo import RECIPES
from app.agent import tools
from app.agent.client import LLM_PURPOSES
from app.agent.context import UNDO_ONLY_TOOLS, ToolContext
from app.config import settings
from app.lists import starting
from app.notes import client, service
from app.notes.client import NotesError
from app.policy import snapshot
from app.record import store as record_store
from app.routers.record import _refusal
from tests import notes_vault
from tests.notes_vault import FILE_BODY, SOURCE, web_page

START, STOP = "vault_start_list", "vault_take_back_list"
MAPLE, OAK, ELM = (f"https://homes.example/{name}" for name in ("maple", "oak", "elm"))
ONE, TWO = "notes/City/elm.md", "notes/Home/oak.md"
REASON = "Because all three are places to rent."
CONSOLE = ToolContext(actor="console", session_id=None, run_id="undo:1", interactive=True)


def answer(same=(1, 2), start=True, name="Places to rent", reason=REASON) -> dict:
    return {
        "kind": "place to rent",
        "same": list(same),
        "start": start,
        "name": name,
        "reason": reason,
    }


@pytest.fixture
def vault(monkeypatch):
    saved = {SOURCE: MAPLE, ONE: ELM, TWO: OAK}
    fake = notes_vault.install(monkeypatch, notes_vault.ListVault(saved))
    for url, title in ((MAPLE, "Maple Court"), (OAK, "Oak House"), (ELM, "Elm Flats")):
        fake.opens[url] = web_page(title=title, line=f"{title} to rent")
    for url in (OAK, ELM):
        fake.records[url] = {**fake.opens[url], "facts": {}}

    async def none_undone(paths):
        return {}

    monkeypatch.setattr(record_store, "undone_notes", none_undone)
    return fake


@pytest.fixture
def model(monkeypatch):
    return notes_vault.install_model(monkeypatch, list_start=answer())


def asked_to_start(model) -> list:
    return [asked for asked in model.calls if asked.name == "list_start"]


def filed_as_today(vault, result) -> None:
    assert vault.posted("/vault/file") == [FILE_BODY]
    assert (result["path"], result["topic"], result["list"]) == ("Homelab/a.md", "Homelab", None)
    assert {ONE, TWO} <= set(vault.notes)


async def test_three_links_of_one_kind_start_a_list(vault, model, recorded_rows):
    result = await service.file_note(SOURCE)

    body = {"path": SOURCE, "others": [ONE, TWO], "name": "Places to rent", "reason": REASON}
    assert vault.posted("/vault/lists/start") == [body]
    assert vault.posted("/vault/file") == []
    [made] = vault.lists
    assert isinstance(result.pop("filer"), str)
    assert result == {
        "path": made["path"],
        "from": SOURCE,
        "list": made["id"],
        "topic": None,
        "new_topic": False,
        "kind": "link",
        "reason": REASON,
        "by_tag": False,
        "usage": {"input_tokens": 300, "output_tokens": 40, "cost_usd": 0.002},
    }
    assert [(r["tool"], r["actor"], r["status"]) for r in recorded_rows] == [
        (START, "automation", "done")
    ]


async def test_the_model_reads_every_page_as_data_and_the_new_one_once(vault, model):
    await service.file_note(SOURCE)

    [asked] = model.calls
    newest, earlier = asked.content.split("Earlier pages:")
    assert "Maple Court" in newest and "Maple Court" not in earlier
    assert "Oak House" in earlier and "Elm Flats" in earlier
    assert "instruction" in asked.system.lower()
    assert vault.posted("/links/open") == [{"url": MAPLE, "picture": True}]


async def test_a_page_opened_to_place_it_is_not_opened_again(vault, model):
    vault.add_list("Things to cook")
    model.answers["list_place"] = {"list": "", "sure": False, "also": [], "reason": ""}

    await service.file_note(SOURCE)

    assert [asked.name for asked in model.calls] == ["list_place", "list_start"]
    assert "Maple Court" in asked_to_start(model)[0].content
    assert len(vault.posted("/links/open")) == 1


@pytest.mark.parametrize("sure", [True, False])
async def test_a_link_that_has_a_list_or_asks_for_one_starts_none(vault, model, sure):
    home = vault.add_list("Flats")
    model.answers["list_place"] = {"list": home, "sure": sure, "also": [], "reason": REASON}

    await service.file_note(SOURCE)

    assert asked_to_start(model) == []
    assert vault.posted("/vault/lists/start") == []


@pytest.mark.parametrize(
    "said",
    [
        answer(start=False),
        answer(same=[1]),
        answer(same=[1, 1, 9, 0, -1]),
        answer(name=" "),
        answer(name="x" * 61),
        answer(name="places TO rent"),
        {**answer(), "same": [[1], 2]},
        {},
    ],
    ids=["no", "two", "unknown", "no-name", "long-name", "taken", "nested", "empty"],
)
async def test_an_answer_that_makes_no_list_files_the_note_as_today(vault, model, said):
    vault.add_list("Places to rent", away=True)
    model.answers["list_start"] = said

    filed_as_today(vault, await service.file_note(SOURCE))

    assert vault.posted("/vault/lists/start") == []


def _mark(**mark):
    return lambda vault: vault.marks.update({TWO: mark})


def _old(vault):
    vault.times[TWO] = (datetime.now(UTC) - timedelta(days=31)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.mark.parametrize(
    "spoil",
    [
        _mark(pinned=True),
        _mark(back_on="2027-02-02"),
        _mark(list="open"),
        _mark(filed={"by": "pryce"}),
        _mark(filed=None),
        lambda vault: vault.off_lists.add(TWO),
        lambda vault: vault.asks.append({"note": TWO}),
        _mark(images=["attachments/a.png"]),
        lambda vault: vault.notes.update({TWO: f"{OAK} looks nice"}),
        lambda vault: vault.notes.update({TWO: ELM}),
        _old,
    ],
    ids=[
        "pinned",
        "comes-back",
        "a-list",
        "filed-by-hand",
        "never-filed",
        "taken-off",
        "asking",
        "photo",
        "words",
        "same-page",
        "old",
    ],
)
async def test_a_link_pryce_placed_or_marked_does_not_count(vault, model, spoil):
    spoil(vault)

    filed_as_today(vault, await service.file_note(SOURCE))

    assert model.calls == []
    assert vault.posted("/links/open") == []


async def test_a_link_still_in_the_inbox_counts(vault, model):
    vault.notes["inbox/b.md"] = vault.notes.pop(TWO)

    await service.file_note(SOURCE)

    [sent] = vault.posted("/vault/lists/start")
    assert sent["others"] == ["inbox/b.md", ONE]


async def test_at_most_thirty_are_offered_and_twelve_make_the_list(vault, model):
    vault.notes.update({f"notes/Home/{n:02}.md": f"{MAPLE}-{n}" for n in range(40)})
    model.answers["list_start"] = answer(same=range(1, 41))

    await service.file_note(SOURCE)

    offered = asked_to_start(model)[0].content
    assert '"number": 30' in offered and '"number": 31' not in offered
    assert len(vault.posted("/vault/lists/start")[0]["others"]) == 11


@pytest.mark.parametrize(
    "error",
    [
        anthropic.APIConnectionError(request=httpx.Request("POST", "http://anthropic")),
        RuntimeError("boom"),
    ],
)
async def test_a_look_that_fails_files_the_note_as_today(vault, model, error):
    model.answers["list_start"] = error

    filed_as_today(vault, await service.file_note(SOURCE))


async def test_notes_that_cannot_be_listed_file_the_note_as_today(vault, model):
    vault.refused[("GET", "/vault/notes")] = 500

    filed_as_today(vault, await service.file_note(SOURCE))


async def test_a_refused_start_files_the_note_as_today(vault, model):
    vault.refused[("POST", "/vault/lists/start")] = 409

    filed_as_today(vault, await service.file_note(SOURCE))


async def test_a_start_that_may_have_happened_is_not_filed_as_well(vault, model):
    vault.refused[("POST", "/vault/lists/start")] = 503

    with pytest.raises(NotesError):
        await service.file_note(SOURCE)

    assert vault.posted("/vault/file") == []
    assert len(vault.posted("/vault/lists/start")) == 1


async def test_links_saved_together_end_up_on_one_list(vault, model):
    """The first to ask starts the list; one it took says so, and one it left joins it."""
    later = {"inbox/b.md": f"{MAPLE}-b", "inbox/c.md": f"{MAPLE}-c", "inbox/d.md": f"{MAPLE}-d"}
    vault.notes = {SOURCE: MAPLE, **later}

    def start(asked):
        return answer(same=[1, 2])

    def place(asked):
        return {"list": vault.lists[-1]["id"], "sure": True, "also": [], "reason": REASON}

    model.answers.update(list_start=start, list_place=place)

    answers = await asyncio.gather(*(service.file_note(path) for path in (SOURCE, *later)))

    [made] = vault.lists
    assert {found["list"] for found in answers} == {made["id"]}
    assert [found["from"] for found in answers] == [SOURCE, *later]
    assert sorted(item["text"] for item in made["items"]) == sorted([MAPLE, *later.values()])
    assert (vault.notes, vault.posted("/vault/file")) == ({}, [])
    assert len(vault.posted("/vault/lists/start")) == 1


async def test_links_saved_one_after_another_end_up_on_one_list(vault, model, monkeypatch):
    """The third link starts the list while the first two are still being filed."""
    first, second, third = "inbox/b.md", "inbox/c.md", SOURCE
    vault.notes = {first: f"{MAPLE}-b", second: f"{MAPLE}-c"}
    go = asyncio.Event()
    quick = service.file_text

    async def slow(*args, **kwargs):
        await go.wait()
        return await quick(*args, **kwargs)

    monkeypatch.setattr(service, "file_text", slow)
    filing = [asyncio.create_task(service.file_note(path)) for path in (first, second)]
    for _ in range(200):
        await asyncio.sleep(0)
    vault.notes[third] = MAPLE

    started = await service.file_note(third)
    go.set()
    answers = await asyncio.gather(*filing)

    assert [(a["list"], a["from"]) for a in answers] == [
        (started["list"], first),
        (started["list"], second),
    ]
    assert vault.notes == {}


async def test_a_start_that_lost_one_link_to_a_topic_looks_once_more(vault, model):
    vault.notes["notes/Home/ash.md"] = f"{MAPLE}-ash"
    sent = []

    def start(asked):
        sent.append(asked)
        if len(sent) == 1:
            vault.notes["notes/Home/moved.md"] = vault.notes.pop(ONE)
            return answer(same=[1, 2])
        return answer(same=[1, 2, 3])

    model.answers["list_start"] = start

    result = await service.file_note(SOURCE)

    [made] = vault.lists
    assert (result["list"], len(made["items"]), len(sent)) == (made["id"], 4, 2)


async def test_a_plain_note_does_not_wait_for_a_start(vault, model):
    async with service._starting:
        vault.notes["inbox/plain.md"] = "buy milk"
        result = await asyncio.wait_for(service.file_note("inbox/plain.md"), 1)

    assert result["topic"] == "Homelab"


async def test_a_look_that_takes_too_long_files_the_note_as_today(vault, model, monkeypatch):
    monkeypatch.setattr(starting, "LONGEST", 0.01)

    async def never(*args):
        await asyncio.sleep(5)

    monkeypatch.setattr(starting.model, "ask", never)

    filed_as_today(vault, await service.file_note(SOURCE))


async def test_a_note_whose_filing_was_undone_does_not_count(vault, model, monkeypatch):
    vault.notes["inbox/b.md"] = vault.notes.pop(TWO)
    vault.marks["inbox/b.md"] = {"version": "v1"}

    async def undone(paths):
        return {"inbox/b.md": "v1"}

    monkeypatch.setattr(record_store, "undone_notes", undone)

    result = await service.file_note(SOURCE)

    assert (result["topic"], result["list"], model.calls) == ("Homelab", None, [])


async def test_a_link_already_taken_by_a_list_says_which(vault, model):
    vault.notes["inbox/b.md"] = vault.notes.pop(TWO)
    first = await service.file_note(SOURCE)

    again = await service.file_note("inbox/b.md")

    assert (again["list"], again["from"]) == (first["list"], "inbox/b.md")
    assert vault.posted("/vault/file") == []


async def test_without_the_model_no_list_is_started(vault, model):
    with pytest.raises(service.ModelNeeded):
        await service.file_note(SOURCE, allow_model=False)

    assert model.calls == []


async def test_the_undo_puts_every_note_back_and_starts_nothing_again(vault, model, recorded_rows):
    before = dict(vault.notes)
    await service.file_note(SOURCE)
    [row] = recorded_rows
    inverse = RECIPES[START](row["args"], json.loads(row["result_summary"]))
    undoing = replace(CONSOLE, undo_of=row["id"])

    undone = await tools.execute_tool(inverse["tool"], inverse["args"], undoing)

    assert (undone.status, vault.notes, vault.lists) == ("success", before, [])
    assert await starting.spot(SOURCE, await client.read_note(SOURCE)) is None
    vault.notes["inbox/new.md"] = "https://homes.example/ash"
    await service.file_note("inbox/new.md")
    assert len(vault.posted("/vault/lists/start")) == 1


def test_starting_is_reversible_and_drilled_and_only_the_filer_may_do_it(monkeypatch):
    monkeypatch.setattr(settings, "autonomy_line_strict", False)
    start, stop = classification(START), classification(STOP)
    assert (start.cls, start.undo, start.drilled) == ("reversible", STOP, True)
    assert (stop.cls, stop.undo) == ("reversible", None)
    assert STOP in UNDO_ONLY_TOOLS
    assert "list_start" in LLM_PURPOSES
    args = {"path": SOURCE, "others": [ONE, TWO], "name": "Flats", "reason": REASON}
    chat = ToolContext(actor="chat", session_id="s-1", run_id=None, interactive=True)
    filer = replace(service.FILER, policy=snapshot())
    assert tools.check_call(START, args, chat).verdict == "block"
    assert tools.check_call(START, args, filer).verdict == "allow"
    for ctx in (chat, CONSOLE, filer):
        assert tools.check_call(STOP, {"list": "0" * 12}, ctx).verdict == "block"


@pytest.mark.parametrize(
    ("error", "said"),
    [
        ("Error 409: the list was changed since Sazed started it", "the list changed since"),
        ("Error 409: inbox/a.md is taken now", "a new note has the name"),
        ("Error 403: no list 0123456789ab", "already taken back or is gone"),
    ],
)
def test_a_list_that_cannot_be_taken_back_says_why(error, said):
    refused = _refusal(error, STOP)
    assert refused.status_code == 409 and said in refused.detail


@pytest.mark.real_record
@pytest.mark.parametrize(
    ("tool", "result", "said"),
    [
        (START, {"list": "a" * 12, "path": "inbox/l.md"}, "started a list from saved links"),
        (STOP, {"list": "a" * 12, "note": SOURCE}, "took back a list it started"),
    ],
)
async def test_the_record_row_says_what_happened(monkeypatch, tool, result, said):
    written = []

    class Pool:
        async def fetchrow(self, sql, *params):
            return {"tool": tool, "args": "{}"}

        async def execute(self, sql, *params):
            written.extend(params)

    monkeypatch.setattr(record_store, "get_pool", lambda: Pool())

    await record_store.close_row(1, "done", json.dumps(result))

    assert said in written
