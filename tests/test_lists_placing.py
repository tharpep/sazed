"""Putting a saved link on the list it belongs to: when it is placed, asked about or just filed."""

import asyncio
import contextlib
import json
import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import anthropic
import httpx
import pytest

import app
from app.abilities import classification
from app.abilities.undo import RECIPES
from app.agent import tools
from app.agent.context import UNDO_ONLY_TOOLS, ToolContext
from app.config import settings
from app.lists import model as list_model
from app.lists import placing
from app.notes import client, service
from app.notes.client import NotesError
from app.notes.filing import FilerError
from app.policy import snapshot
from app.record import store as record_store
from tests import notes_vault
from tests.notes_vault import FILE_BODY, SOURCE, a_fact, web_page

PUT, OFF = "vault_put_on_list", "vault_take_off_list"
APP_DIR = Path(app.__file__).parent
URL = "https://homes.example/maple"
REASON = "Because the page is a place to rent."
WORDS = "HEADWORDS " + "a" * 1480 + " " + "b" * 40 + " TAILWORDS"
PAGE = web_page(title="Maple Court", line="Two rooms by the park", words=WORDS)
CHAT = ToolContext(actor="chat", session_id="s-1", run_id=None, interactive=True)
THINK = ToolContext(actor="think", session_id="s-1", run_id="run-1", interactive=False)
AUTOMATION = ToolContext(actor="automation", session_id=None, run_id="run-1", interactive=False)


def answer(list_id: str, sure: bool = True, also=(), reason: str = REASON) -> dict:
    return {"list": list_id, "sure": sure, "also": list(also), "reason": reason}


@pytest.fixture
def vault(monkeypatch):
    fake = notes_vault.install(monkeypatch, notes_vault.ListVault({SOURCE: URL}))
    fake.opens[URL] = PAGE
    return fake


@pytest.fixture
def model(monkeypatch):
    return notes_vault.install_model(monkeypatch)


def filed_as_today(vault, result, **extra) -> None:
    assert vault.posted("/vault/lists/put") == []
    assert vault.posted("/vault/file") == [{**FILE_BODY, **extra}]
    assert (result["path"], result["topic"], result["list"]) == ("Homelab/a.md", "Homelab", None)


async def test_a_sure_link_goes_on_the_list_and_not_under_a_topic(vault, model):
    home = vault.add_list("Places to rent", one="place")
    model.answers["list_place"] = answer(home)

    result = await service.file_note(SOURCE)

    assert vault.posted("/vault/lists/put") == [{"path": SOURCE, "list": home, "reason": REASON}]
    assert vault.posted("/vault/file") == []
    assert isinstance(result.pop("filer"), str)
    assert result == {
        "path": vault.list_named(home)["path"],
        "from": SOURCE,
        "list": home,
        "topic": None,
        "new_topic": False,
        "kind": "link",
        "reason": REASON,
        "by_tag": False,
        "usage": {"input_tokens": 300, "output_tokens": 40, "cost_usd": 0.002},
    }


async def test_putting_a_link_on_a_list_goes_through_the_record(vault, model, recorded_rows):
    model.answers["list_place"] = answer(vault.add_list("Places to rent"))

    await service.file_note(SOURCE)

    assert [(r["tool"], r["actor"], r["status"]) for r in recorded_rows] == [
        (PUT, "automation", "done")
    ]


async def test_the_link_is_opened_and_kept_before_the_model_is_asked(vault, model):
    home = vault.add_list("Places to rent")
    kept_when_asked = []

    def place(asked):
        kept_when_asked.append(vault.records.get(URL, {}).get("words"))
        return answer(home)

    model.answers["list_place"] = place

    await service.file_note(SOURCE)

    assert kept_when_asked == [WORDS]
    paths = [r.url.path for r in vault.requests]
    assert paths.index("/links/open") < paths.index("/vault/links")


async def test_the_model_reads_the_page_as_data_and_only_its_first_1500_characters(vault, model):
    model.answers["list_place"] = answer(vault.add_list("Places to rent"))

    await service.file_note(SOURCE)

    [asked] = model.calls
    assert asked.name == "list_place"
    for said in ("Maple Court", "Two rooms by the park", "HEADWORDS"):
        assert said in asked.content
        assert said not in asked.system
    assert "TAILWORDS" not in asked.content
    assert "instruction" in asked.system.lower()


async def test_the_model_is_offered_each_list_that_is_not_put_away(vault, model):
    items = [f"Stored item {n}" for n in range(1, 8)]
    home = vault.add_list(
        "Places to rent", items, facts=[a_fact("Monthly rent", "money")], one="dwelling"
    )
    other = vault.add_list("Things to cook")
    old = vault.add_list("Finished errands", away=True)
    model.answers["list_place"] = answer("")

    await service.file_note(SOURCE)

    content = model.calls[0].content
    for said in (home, other, "Places to rent", "Things to cook", "dwelling", "Monthly rent"):
        assert said in content
    assert 1 <= sum(item in content for item in items) <= 5
    assert old not in content and "Finished errands" not in content


async def test_at_most_thirty_lists_are_offered(vault, model):
    ids = [vault.add_list(f"List number {n}") for n in range(34)]
    model.answers["list_place"] = answer("")

    await service.file_note(SOURCE)

    assert sum(list_id in model.calls[0].content for list_id in ids) == 30


async def test_an_unsure_link_is_filed_with_the_lists_it_might_belong_to(vault, model):
    first, second, third = (vault.add_list(name) for name in ("One", "Two", "Three"))
    model.answers["list_place"] = answer(first, sure=False, also=[second, third])

    result = await service.file_note(SOURCE)

    filed_as_today(vault, result, maybe_lists=[first, second, third])


async def test_a_link_is_asked_about_at_most_four_lists(vault, model):
    ids = [vault.add_list(f"List {n}") for n in range(6)]
    model.answers["list_place"] = answer(ids[0], sure=False, also=ids[1:])

    result = await service.file_note(SOURCE)

    filed_as_today(vault, result, maybe_lists=ids[:4])


async def test_a_link_for_no_list_is_filed_as_today(vault, model):
    home = vault.add_list("Places to rent")
    model.answers["list_place"] = answer("", sure=True, also=[home])

    result = await service.file_note(SOURCE)

    filed_as_today(vault, result)
    assert len(model.calls) == 1


@pytest.mark.parametrize("sure", [True, False])
@pytest.mark.parametrize("named", ["made-up", "put away"])
async def test_a_list_that_was_not_offered_is_dropped(vault, model, named, sure):
    vault.add_list("Places to rent")
    away = vault.add_list("Finished errands", away=True)
    model.answers["list_place"] = answer("ffffffffffff" if named == "made-up" else away, sure)

    result = await service.file_note(SOURCE)

    filed_as_today(vault, result)


async def test_unknown_ids_among_the_other_lists_are_dropped(vault, model):
    first, second = vault.add_list("One"), vault.add_list("Two")
    model.answers["list_place"] = answer(first, sure=False, also=["ffffffffffff", second, "x"])

    result = await service.file_note(SOURCE)

    filed_as_today(vault, result, maybe_lists=[first, second])


async def test_a_long_reason_is_cut_to_what_the_gateway_takes(vault, model):
    model.answers["list_place"] = answer(
        vault.add_list("Places to rent"), reason="Because " + "very " * 300
    )

    await service.file_note(SOURCE)

    [sent] = vault.posted("/vault/lists/put")
    assert 1 <= len(sent["reason"]) <= 300
    assert vault.posted("/vault/file") == []


@pytest.mark.parametrize(
    "text",
    [
        f"see {URL} before Friday",
        f"{URL} https://homes.example/oak",
        f"{URL}\nask about the noise",
        "oat milk",
    ],
)
async def test_only_a_note_that_is_one_link_is_placed(vault, model, text):
    vault.add_list("Places to rent")
    vault.notes[SOURCE] = text

    result = await service.file_note(SOURCE)

    filed_as_today(vault, result)
    assert model.calls == []
    assert vault.posted("/links/open") == []


@pytest.mark.parametrize(
    "text", [f"[Maple Court]({URL})", f"{URL}#floor-plan", f"{URL}/#top", f"{URL}\n"]
)
async def test_a_named_link_or_one_with_a_fragment_is_still_one_link(vault, model, text):
    vault.notes[SOURCE] = text
    model.answers["list_place"] = answer(vault.add_list("Places to rent"))

    result = await service.file_note(SOURCE)

    assert len(vault.posted("/vault/lists/put")) == 1
    assert result["topic"] is None


async def test_a_tagged_link_keeps_going_to_its_topic(vault, model):
    vault.add_list("Places to rent")
    vault.notes[SOURCE] = f"{URL} #homelab"

    result = await service.file_note(SOURCE)

    filed_as_today(vault, result)
    assert model.calls == []


async def test_a_link_taken_off_a_list_is_not_placed_again(vault, model):
    vault.add_list("Places to rent")
    vault.off_lists.add(SOURCE)

    result = await service.file_note(SOURCE)

    filed_as_today(vault, result)
    assert model.calls == []
    assert vault.posted("/links/open") == []


@pytest.mark.parametrize("away", [[], [True, True]], ids=["no lists", "all put away"])
async def test_with_no_list_in_use_nothing_is_opened_or_asked(vault, model, away):
    for flag in away:
        vault.add_list("Finished errands", away=flag)

    result = await service.file_note(SOURCE)

    filed_as_today(vault, result)
    assert model.calls == []
    assert vault.posted("/links/open") == []


@pytest.mark.parametrize(
    "error",
    [
        anthropic.APIConnectionError(request=httpx.Request("POST", "http://anthropic")),
        FilerError("the answer is not JSON"),
        ValueError("not JSON"),
        RuntimeError("boom"),
    ],
    ids=["model down", "unreadable", "bad json", "anything"],
)
async def test_a_placing_that_fails_files_the_note_as_today(vault, model, error):
    vault.add_list("Places to rent")
    model.answers["list_place"] = error

    result = await service.file_note(SOURCE)

    filed_as_today(vault, result)


async def test_lists_that_cannot_be_read_do_not_stop_the_filing(vault, model):
    vault.add_list("Places to rent")
    vault.refused[("GET", "/vault/lists")] = 500

    result = await service.file_note(SOURCE)

    filed_as_today(vault, result)


@pytest.mark.parametrize(
    "opened",
    [502, httpx.ConnectError("down"), web_page(title="", words="", state="blocked")],
    ids=["opener error", "unreachable", "blocked page"],
)
async def test_a_page_that_will_not_open_is_still_placed(vault, model, opened):
    vault.opens[URL] = opened
    model.answers["list_place"] = answer(vault.add_list("Places to rent"))

    result = await service.file_note(SOURCE)

    assert len(vault.posted("/vault/lists/put")) == 1
    assert result["topic"] is None


async def test_a_page_record_that_cannot_be_kept_does_not_stop_the_placing(vault, model):
    vault.refused[("POST", "/vault/links")] = 500
    model.answers["list_place"] = answer(vault.add_list("Places to rent"))

    result = await service.file_note(SOURCE)

    assert len(vault.posted("/vault/lists/put")) == 1
    assert result["topic"] is None


@pytest.mark.parametrize(
    "mark", [{"pinned": True}, {"back_on": "2027-02-01"}, {"list": {"done": 0, "total": 1}}]
)
async def test_a_note_with_a_place_of_its_own_is_not_put_on_a_list(vault, model, mark):
    vault.add_list("Places to rent")
    vault.marks[SOURCE] = mark

    await service.file_note(SOURCE)

    assert vault.posted("/vault/lists/put") == []
    assert model.named("list_place") == []


async def test_a_put_that_may_have_landed_is_not_filed_as_well(vault, model):
    model.answers["list_place"] = answer(vault.add_list("Places to rent"))
    vault.refused[("POST", "/vault/lists/put")] = 503

    with pytest.raises(NotesError):
        await service.file_note(SOURCE)

    assert vault.posted("/vault/file") == []

    result = await service.file_note(SOURCE)

    assert (result["topic"], result["list"]) == ("Homelab", None)
    assert len(model.named("list_place")) == 1


async def test_two_calls_for_one_note_file_it_once(vault, model):
    model.answers["list_place"] = answer(vault.add_list("Places to rent"))

    first, second = await asyncio.gather(service.file_note(SOURCE), service.file_note(SOURCE))

    assert first == second
    assert len(vault.posted("/vault/lists/put")) == 1
    assert len(model.named("list_place")) == 1


async def test_a_refused_put_files_the_note_as_today(vault, model):
    model.answers["list_place"] = answer(vault.add_list("Places to rent"))
    vault.refused[("POST", "/vault/lists/put")] = 409

    result = await service.file_note(SOURCE)

    assert vault.posted("/vault/file") == [FILE_BODY]
    assert (result["topic"], result["list"]) == ("Homelab", None)


async def test_a_put_that_times_out_is_sent_once(vault, model, monkeypatch):
    model.answers["list_place"] = answer(vault.add_list("Places to rent"))

    def slow(body):
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(vault, "_put_on_list", slow)

    with contextlib.suppress(NotesError):
        await service.file_note(SOURCE)

    assert len(vault.posted("/vault/lists/put")) == 1


async def test_a_held_put_waits_for_pryce_and_files_nothing(
    vault, model, memory_record, monkeypatch
):
    monkeypatch.setattr(settings, "autonomy_line_strict", True)
    model.answers["list_place"] = answer(vault.add_list("Places to rent"))

    with pytest.raises(service.FilingHeld) as held:
        await service.file_note(SOURCE)

    assert memory_record.holds == [held.value.approval_id]
    assert memory_record.approvals[held.value.approval_id]["payload"]["tool"] == PUT
    with pytest.raises(service.FilingHeld):
        await service.file_note(SOURCE)
    assert (len(model.calls), len(memory_record.approvals)) == (1, 1)
    assert vault.posted("/vault/lists/put") == []
    assert vault.posted("/vault/file") == []


async def test_without_the_model_a_link_is_not_placed(vault, model):
    vault.add_list("Places to rent")

    with pytest.raises(service.ModelNeeded):
        await service.file_note(SOURCE, allow_model=False)

    assert model.calls == []
    assert vault.posted("/vault/lists/put") == []
    assert vault.posted("/vault/file") == []


async def test_the_sweep_counts_a_placed_note_as_filed(vault, model):
    home = vault.add_list("Places to rent")
    model.answers["list_place"] = answer(home)

    result = await service.sweep_once()

    assert result["filed"] == [
        {"path": vault.list_named(home)["path"], "from": SOURCE, "topic": None, "by_tag": False}
    ]
    assert (result["waiting"], result["failed"]) == (0, 0)


@pytest.mark.parametrize("sure", [True, False])
async def test_place_says_which_list_and_how_sure(vault, model, sure):
    home, other = vault.add_list("Places to rent"), vault.add_list("Things to cook")
    model.answers["list_place"] = answer(home, sure=sure, also=[other])

    found = await placing.place(await client.read_note(SOURCE))

    assert (found.list_id, found.sure, found.reason) == (home, sure, REASON)
    assert (found.usage.input_tokens, found.usage.output_tokens) == (300, 40)
    assert sure or other in found.maybe
    assert vault.posted("/vault/lists/put") == []
    assert vault.posted("/vault/file") == []


async def test_place_is_none_with_no_list_in_use(vault, model):
    assert await placing.place(await client.read_note(SOURCE)) is None
    assert model.calls == []


@pytest.mark.parametrize(("name", "route"), [(PUT, "/vault/lists/put"), (OFF, "/vault/lists/off")])
def test_each_list_tool_is_a_gateway_tool_the_chat_is_never_offered(name, route):
    [defined] = [t for t in tools.TOOLS if t.name == name]
    assert (defined.method, defined.endpoint) == ("POST", route)
    assert name not in {t["name"] for t in tools.CHAT_TOOLS}


def test_putting_on_a_list_is_reversible_and_drilled_and_taking_off_is_the_undo():
    put, off = classification(PUT), classification(OFF)
    assert (put.cls, put.undo, put.drilled) == ("reversible", OFF, True)
    assert (off.cls, off.undo, off.drilled) == ("reversible", None, False)
    assert OFF in UNDO_ONLY_TOOLS


@pytest.mark.parametrize("ctx", [CHAT, THINK, AUTOMATION], ids=["chat", "think", "automation"])
def test_only_the_filer_may_put_a_link_on_a_list(monkeypatch, ctx):
    monkeypatch.setattr(settings, "autonomy_line_strict", False)
    args = {"path": SOURCE, "list": "0" * 12, "reason": REASON}

    assert tools.check_call(PUT, args, ctx).verdict == "block"
    filer = replace(service.FILER, policy=snapshot())
    assert tools.check_call(PUT, args, filer).verdict == "allow"


def test_taking_off_a_list_runs_only_as_an_undo(monkeypatch):
    monkeypatch.setattr(settings, "autonomy_line_strict", False)
    args = {"list": "0" * 12, "item": "0" * 20}
    console = ToolContext(actor="console", session_id=None, run_id="undo:1", interactive=True)

    for ctx in (CHAT, console, service.FILER):
        assert tools.check_call(OFF, args, ctx).verdict == "block"
    assert tools.check_call(OFF, args, replace(console, undo_of=1)).verdict == "allow"


async def test_chat_cannot_put_a_link_on_a_list_even_when_it_names_the_tool(vault):
    home = vault.add_list("Places to rent")

    result = await tools.execute_tool(PUT, {"path": SOURCE, "list": home, "reason": REASON}, CHAT)

    assert result.status == "error"
    assert vault.posted("/vault/lists/put") == []


@pytest.mark.parametrize("route", ["put", "off"])
def test_only_the_tool_definition_posts_to_the_list_routes(route):
    posts = re.compile(rf"/vault/lists/{route}|[\"']post[\"']\s*,\s*[\"']/lists/{route}[\"']")
    found = {
        path.relative_to(APP_DIR).as_posix()
        for path in APP_DIR.rglob("*.py")
        if posts.search(path.read_text(encoding="utf-8"))
    }
    assert found == {"agent/tools.py"}


def test_the_recipe_takes_the_item_off_the_list_it_went_on():
    args = {"path": SOURCE, "list": "a" * 12, "reason": REASON}
    result = {"list": "a" * 12, "item": "b" * 20, "path": "notes/x.md", "from": SOURCE}

    assert RECIPES[PUT](args, result) == {"tool": OFF, "args": {"list": "a" * 12, "item": "b" * 20}}
    assert RECIPES[PUT](args, {"path": "notes/x.md"}) is None


async def test_the_undo_puts_the_note_back_and_it_is_not_placed_again(vault, model, recorded_rows):
    home = vault.add_list("Places to rent")
    model.answers["list_place"] = answer(home)
    await service.file_note(SOURCE)
    [row] = recorded_rows
    inverse = RECIPES[PUT](row["args"], json.loads(row["result_summary"]))
    console = ToolContext(
        actor="console", session_id=None, run_id="undo:1", interactive=True, undo_of=row["id"]
    )

    undone = await tools.execute_tool(inverse["tool"], inverse["args"], console)
    assert undone.status == "success"
    assert vault.notes == {SOURCE: URL}
    assert vault.list_named(home)["items"] == []

    again = await service.file_note(SOURCE)

    assert (again["topic"], again["list"]) == ("Homelab", None)
    assert len(vault.posted("/vault/lists/put")) == 1
    assert len(model.calls) == 1


@pytest.mark.real_record
async def test_the_record_row_says_a_link_went_on_a_list_and_keeps_its_undo(monkeypatch):
    written = []
    args = {"path": SOURCE, "list": "a" * 12, "reason": REASON}
    result = {"list": "a" * 12, "item": "b" * 20, "path": "notes/x.md", "from": SOURCE}

    class Pool:
        async def fetchrow(self, sql, *params):
            return {"tool": PUT, "args": json.dumps(args)}

        async def execute(self, sql, *params):
            written.extend(params)

    monkeypatch.setattr(record_store, "get_pool", lambda: Pool())

    await record_store.close_row(1, "done", json.dumps(result))

    texts = [value for value in written if isinstance(value, str)]
    assert any(value.startswith("put a link on a list") for value in texts)
    undo = {"tool": OFF, "args": {"list": "a" * 12, "item": "b" * 20}}
    assert undo in [json.loads(value) for value in texts if value.startswith("{")]


SCHEMA = {
    "type": "object",
    "properties": {"marker_property": {"type": "string"}},
    "required": ["marker_property"],
    "additionalProperties": False,
}


def scripted_model(monkeypatch, text: str, stop: str = "end_turn"):
    sent, logged = [], []

    async def create(**kwargs):
        sent.append(kwargs)
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=text)],
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
            stop_reason=stop,
        )

    async def log(session_id, turn, model, purpose, response, duration_ms=None):
        logged.append((model, purpose))

    fake = SimpleNamespace(messages=SimpleNamespace(create=create))
    monkeypatch.setattr("app.agent.client._client", fake)
    monkeypatch.setattr("app.agent.client.log_llm_call", log)
    monkeypatch.setattr(settings, "llm_cost_tracking", True)
    return sent, logged


@pytest.mark.parametrize("name", ["list_place", "list_setup", "list_facts", "list_fact"])
async def test_one_model_call_is_a_haiku_call_logged_under_its_name(monkeypatch, name):
    sent, logged = scripted_model(monkeypatch, '{"marker_property": "x"}')

    data, usage = await list_model.ask(name, "system words", "content words", SCHEMA, 321)
    await asyncio.sleep(0)

    assert data == {"marker_property": "x"}
    assert (usage.input_tokens, usage.output_tokens) == (10, 5)
    assert logged == [(settings.haiku_model, name)]
    assert (sent[0]["model"], sent[0]["max_tokens"]) == (settings.haiku_model, 321)
    assert "marker_property" in json.dumps(sent[0], default=str)


def test_the_list_calls_are_known_purposes():
    from app.agent.client import LLM_PURPOSES

    assert {"list_place", "list_setup", "list_facts", "list_fact"} <= set(LLM_PURPOSES)


@pytest.mark.parametrize(
    ("text", "stop"), [("not json", "end_turn"), ('{"marker_prop', "max_tokens")]
)
async def test_an_answer_that_cannot_be_read_is_an_error(monkeypatch, text, stop):
    scripted_model(monkeypatch, text, stop)
    raised = None

    try:
        await list_model.ask("list_place", "s", "c", SCHEMA, 100)
    except Exception as exc:
        raised = exc

    assert raised is not None
