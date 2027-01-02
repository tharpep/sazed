"""Card 70957fff, slice 3: the drill named by vault_file_note's ability file."""

import httpx
import pytest
from fastapi import FastAPI

from app.config import settings
from app.notes import service
from app.routers import record as record_router
from tests import notes_vault
from tests.db import conftest as database

pytestmark = pytest.mark.real_record

database_dsn = database.database_dsn
pool = database.pool


async def test_filing_round_trip(pool, monkeypatch):
    """A filing and then Undo through the route leave the inbox bytes back and both rows linked."""
    monkeypatch.setattr(settings, "autonomy_line_strict", False)
    monkeypatch.setattr(settings, "api_key", "")
    vault = notes_vault.install(monkeypatch, notes_vault.StatefulVault())
    before = dict(vault.notes)
    await service.file_note(notes_vault.SOURCE)
    assert set(vault.notes) == {notes_vault.FILED_PATH}
    filing = await pool.fetchrow("SELECT * FROM change_record WHERE tool = 'vault_file_note'")

    api = FastAPI()
    api.include_router(record_router.router, prefix="/record")
    transport = httpx.ASGITransport(app=api, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        resp = await http.post(f"/record/lines/record:{filing['id']}/undo")

    assert resp.status_code == 200
    assert vault.notes[notes_vault.SOURCE].encode() == before[notes_vault.SOURCE].encode()
    assert notes_vault.FILED_PATH not in vault.notes
    assert vault.notes == before
    [undone] = await pool.fetch("SELECT * FROM change_record WHERE tool = 'vault_unfile_note'")
    assert (filing["status"], undone["status"]) == ("done", "done")
    assert undone["undo_of"] == filing["id"]
    assert undone["actor"] == "console"


async def test_put_on_list_round_trip(pool, monkeypatch):
    """A link put on a list and then Undo leave the list without it and the inbox bytes back."""
    monkeypatch.setattr(settings, "autonomy_line_strict", False)
    monkeypatch.setattr(settings, "api_key", "")
    url = "https://homes.example/maple"
    vault = notes_vault.install(monkeypatch, notes_vault.ListVault({notes_vault.SOURCE: url}))
    home = vault.add_list("Places to rent", ["oat milk"])
    notes_vault.install_model(
        monkeypatch,
        list_place={"list": home, "sure": True, "also": [], "reason": "Because it is a flat."},
    )
    before = dict(vault.notes)
    items = list(vault.list_named(home)["items"])
    await service.file_note(notes_vault.SOURCE)
    assert notes_vault.SOURCE not in vault.notes
    put = await pool.fetchrow("SELECT * FROM change_record WHERE tool = 'vault_put_on_list'")
    assert put["effect"].startswith("put a link on a list")

    api = FastAPI()
    api.include_router(record_router.router, prefix="/record")
    transport = httpx.ASGITransport(app=api, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        resp = await http.post(f"/record/lines/record:{put['id']}/undo")

    assert resp.status_code == 200
    assert vault.notes == before
    assert vault.list_named(home)["items"] == items
    assert vault.off_lists == {notes_vault.SOURCE}
    [undone] = await pool.fetch("SELECT * FROM change_record WHERE tool = 'vault_take_off_list'")
    assert (put["status"], undone["status"]) == ("done", "done")
    assert undone["undo_of"] == put["id"]
    assert undone["actor"] == "console"


async def test_started_list_round_trip(pool, monkeypatch):
    """A list started from three links and then Undo leave no list and every note back."""
    monkeypatch.setattr(settings, "autonomy_line_strict", False)
    monkeypatch.setattr(settings, "api_key", "")
    saved = {
        notes_vault.SOURCE: "https://homes.example/maple",
        "notes/Home/oak.md": "https://homes.example/oak",
        "notes/Home/elm.md": "https://homes.example/elm",
    }
    vault = notes_vault.install(monkeypatch, notes_vault.ListVault(saved))
    reason = "Because all are places to rent."
    answer = {"kind": "flat", "same": [1, 2], "start": True, "name": "Flats", "reason": reason}
    notes_vault.install_model(monkeypatch, list_start=answer)
    await service.file_note(notes_vault.SOURCE)
    assert (vault.notes, [one["name"] for one in vault.lists]) == ({}, ["Flats"])
    begun = await pool.fetchrow("SELECT * FROM change_record WHERE tool = 'vault_start_list'")
    assert begun["effect"] == "started a list from saved links"

    api = FastAPI()
    api.include_router(record_router.router, prefix="/record")
    transport = httpx.ASGITransport(app=api, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        resp = await http.post(f"/record/lines/record:{begun['id']}/undo")

    assert resp.status_code == 200
    assert (vault.notes, vault.lists, vault.off_lists) == (saved, [], set(saved))
    [undone] = await pool.fetch("SELECT * FROM change_record WHERE tool = 'vault_take_back_list'")
    assert (begun["status"], undone["status"]) == ("done", "done")
    assert (undone["undo_of"], undone["actor"]) == (begun["id"], "console")
