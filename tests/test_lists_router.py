"""The console's three list routes: ask for a fact, open a page again, paste a page's words."""

import asyncio
from contextlib import suppress

import httpx
import pytest
from fastapi import FastAPI

from app.config import settings
from app.notes import links
from app.routers import lists as lists_router
from tests import notes_vault
from tests.notes_vault import a_fact, shaped, web_page

URL = "https://homes.example/maple"
WORDS = "Two bedrooms. Pet fee $35."
PET_FEE = {"kind": "money", "unit": "a month", "better": "low", "event": False}
RENT = a_fact("Rent", "money")


@pytest.fixture
async def vault(monkeypatch):
    fake = notes_vault.install(monkeypatch, notes_vault.ListVault({}))
    monkeypatch.setattr(links, "_looking", asyncio.Lock())
    monkeypatch.setattr(links, "_soon", None)
    monkeypatch.setattr(links, "_next", None)
    yield fake
    with suppress(asyncio.CancelledError):
        await links.stop()


@pytest.fixture
def model(monkeypatch):
    return notes_vault.install_model(
        monkeypatch,
        list_fact=shaped(PET_FEE),
        list_facts={"pet-fee": "$35", "rent": None},
    )


@pytest.fixture
async def http():
    api = FastAPI()
    api.include_router(lists_router.router, prefix="/notes/lists")
    transport = httpx.ASGITransport(app=api, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def until(done) -> None:
    for _ in range(300):
        if done():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the reading never happened")


def facts_written(vault) -> dict:
    found = {}
    for body in vault.posted("/vault/links/facts"):
        found.update(body["facts"])
    return found


def one_item_list(vault, facts=(RENT,), record: dict | None = None) -> tuple[str, str]:
    vault.records[URL] = record or {**web_page(words=WORDS), "facts": {}}
    home = vault.add_list("Places to rent", [URL], facts=facts)
    return home, vault.list_named(home)["items"][0]["id"]


async def test_a_new_fact_is_typed_from_its_label_and_kept(vault, model, http):
    home, _ = one_item_list(vault)
    model.answers["list_fact"] = shaped({**PET_FEE, "label": "Another name", "key": "other"})

    resp = await http.post(f"/notes/lists/{home}/facts", json={"label": "Pet fee"})

    assert resp.status_code == 200
    assert resp.json()["id"] == home
    assert [f["key"] for f in resp.json()["facts"]] == ["rent", "pet-fee"]
    [kept] = vault.posted("/vault/lists/keeps")
    [fact] = kept["facts"]
    assert kept["list"] == home
    assert (fact["key"], fact["label"], fact["kind"]) == ("pet-fee", "Pet fee", "money")
    assert (fact["unit"], fact["better"]) == ("a month", "low")


async def test_the_model_is_told_the_label_the_list_and_its_other_facts(vault, model, http):
    home, _ = one_item_list(vault)

    await http.post(f"/notes/lists/{home}/facts", json={"label": "Pet fee"})

    [asked] = model.named("list_fact")
    for said in ("Pet fee", "Places to rent", "Rent"):
        assert said in asked.content


async def test_a_new_fact_is_then_read_from_the_saved_pages(vault, model, http):
    home, _ = one_item_list(vault)

    await http.post(f"/notes/lists/{home}/facts", json={"label": "Pet fee"})

    await until(lambda: "pet-fee" in facts_written(vault))
    assert facts_written(vault)["pet-fee"] == {"kind": "money", "value": 35}


async def test_a_kind_that_is_not_one_is_never_kept(vault, model, http):
    home, _ = one_item_list(vault)
    model.answers["list_fact"] = shaped({**PET_FEE, "kind": "rainbow"})

    await http.post(f"/notes/lists/{home}/facts", json={"label": "Pet fee"})

    kinds = [f["kind"] for body in vault.posted("/vault/lists/keeps") for f in body["facts"]]
    assert set(kinds) <= {"money", "number", "words", "date", "yes"}


async def test_a_fact_for_a_list_that_is_not_there_is_404(vault, model, http):
    one_item_list(vault)

    resp = await http.post("/notes/lists/ffffffffffff/facts", json={"label": "Pet fee"})

    assert resp.status_code == 404
    assert model.calls == []
    assert vault.posted("/vault/lists/keeps") == []


@pytest.mark.parametrize(
    ("facts", "label"),
    [
        ([RENT], "Rent"),
        ([RENT], "rent"),
        ([a_fact(f"Fact {n}") for n in range(12)], "Pet fee"),
    ],
    ids=["there", "there in another case", "twelve already"],
)
async def test_a_fact_that_cannot_be_added_is_409(vault, model, http, facts, label):
    home, _ = one_item_list(vault, facts=facts)

    resp = await http.post(f"/notes/lists/{home}/facts", json={"label": label})

    assert resp.status_code == 409
    assert vault.posted("/vault/lists/keeps") == []


@pytest.mark.parametrize("label", ["", "x" * 41, "Note", "Step"])
async def test_a_label_no_fact_may_have_is_refused(vault, model, http, label):
    home, _ = one_item_list(vault)

    resp = await http.post(f"/notes/lists/{home}/facts", json={"label": label})

    assert 400 <= resp.status_code < 500
    assert vault.posted("/vault/lists/keeps") == []


async def test_try_again_opens_the_page_records_it_and_reads_it(vault, model, http):
    home, item = one_item_list(vault, record={"state": "blocked", "facts": {}})
    vault.opens[URL] = web_page(title="Maple Court", words=WORDS)

    resp = await http.post(f"/notes/lists/{home}/items/{item}/again")

    assert (resp.status_code, resp.json()) == (200, {"state": "ok"})
    assert vault.posted("/links/open")[0]["url"] == URL
    kept = vault.posted("/vault/links")[0]
    assert (kept["url"], kept["state"], kept["words"]) == (URL, "ok", WORDS)
    await until(lambda: "rent" in facts_written(vault))


@pytest.mark.parametrize("state", ["blocked", "missing", "not_allowed"])
async def test_try_again_says_when_the_page_still_cannot_be_read(vault, model, http, state):
    home, item = one_item_list(vault, record={"state": "blocked", "facts": {}})
    vault.opens[URL] = web_page(title="", words="", state=state)

    resp = await http.post(f"/notes/lists/{home}/items/{item}/again")

    assert (resp.status_code, resp.json()) == (200, {"state": state})
    assert vault.posted("/vault/links")[0]["state"] == state


async def test_pasted_words_become_the_pages_words_and_are_read(vault, model, http):
    home, item = one_item_list(vault, record={"state": "blocked", "facts": {}})

    resp = await http.post(f"/notes/lists/{home}/items/{item}/words", json={"text": WORDS})

    assert (resp.status_code, resp.json()) == (200, {"ok": True})
    assert vault.posted("/vault/links") == [{"url": URL, "state": "ok", "words": WORDS}]
    await until(lambda: "rent" in facts_written(vault))
    assert vault.posted("/links/open") == []


@pytest.mark.parametrize(("length", "status"), [(0, 422), (100_000, 200), (100_001, 422)])
async def test_pasted_words_are_bounded(vault, model, http, length, status):
    home, item = one_item_list(vault, record={"state": "blocked", "facts": {}})
    path = f"/notes/lists/{home}/items/{item}/words"

    resp = await http.post(path, json={"text": "x" * length})

    assert resp.status_code == status
    assert len(vault.posted("/vault/links")) == (status == 200)


@pytest.mark.parametrize(("action", "body"), [("again", None), ("words", {"text": "Rent $1"})])
@pytest.mark.parametrize("missing", ["list", "item"])
async def test_a_page_of_no_item_is_404(vault, model, http, action, body, missing):
    home, item = one_item_list(vault)
    if missing == "list":
        home = "ffffffffffff"
    else:
        item = "f" * 20

    resp = await http.post(f"/notes/lists/{home}/items/{item}/{action}", json=body)

    assert resp.status_code == 404
    assert vault.posted("/links/open") == []
    assert vault.posted("/vault/links") == []


@pytest.mark.parametrize(("action", "body"), [("again", None), ("words", {"text": "Rent $1"})])
async def test_an_item_that_is_not_a_link_has_no_page(vault, model, http, action, body):
    home = vault.add_list("Shopping", ["oat milk"])
    item = vault.list_named(home)["items"][0]["id"]

    resp = await http.post(f"/notes/lists/{home}/items/{item}/{action}", json=body)

    assert 400 <= resp.status_code < 500
    assert vault.posted("/links/open") == []
    assert vault.posted("/vault/links") == []


@pytest.mark.parametrize(
    "path",
    [
        "/notes/lists/ffffffffffff/facts",
        f"/notes/lists/ffffffffffff/items/{'f' * 20}/again",
        f"/notes/lists/ffffffffffff/items/{'f' * 20}/words",
    ],
    ids=["facts", "again", "words"],
)
async def test_the_app_mounts_the_list_routes_behind_the_key(vault, model, monkeypatch, path):
    from app.main import app as api

    monkeypatch.setattr(settings, "api_key", "k")
    body = {"label": "Pet fee", "text": "words"}
    transport = httpx.ASGITransport(app=api, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        refused = await client.post(path, json=body)
        allowed = await client.post(path, json=body, headers={"X-API-Key": "k"})

    assert refused.status_code in (401, 403)
    assert allowed.status_code == 404
    assert allowed.json()["detail"] != "Not Found"


async def test_a_look_opens_a_link_just_added_and_reads_its_facts(vault, model, http):
    vault.saved_page(URL, words="Rent $1,450 a month.")
    del vault.records[URL]
    vault.due = [{"url": URL, "picture": False}]
    vault.add_list("Homes", [URL], facts=[RENT])

    resp = await http.post("/notes/lists/look")

    assert resp.status_code == 202
    await until(lambda: "rent" in facts_written(vault))
