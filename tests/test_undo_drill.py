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
