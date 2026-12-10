"""Card 08add740: the notes filer files through execute_tool, so the check and the record see it."""

import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import app
from app.abilities import classification
from app.agent import tools
from app.notes import service
from tests import notes_vault
from tests.notes_vault import FILING

APP_DIR = Path(app.__file__).parent
FILING_TOOL = "vault_file_note"
POSTS_TO_FILE_ROUTE = re.compile(r"/vault/file|[\"']post[\"']\s*,\s*[\"']/file[\"']")


@pytest.fixture
def vault(monkeypatch):
    return notes_vault.install(monkeypatch)


def test_the_filing_tool_is_a_classified_gateway_tool_for_the_file_route():
    """vault_file_note is defined once, POSTs /vault/file, and has a class in an ability file."""
    [defined] = [t for t in tools.TOOLS if t.name == FILING_TOOL]
    assert (defined.method, defined.endpoint) == ("POST", "/vault/file")
    assert classification(FILING_TOOL) is not None


async def test_filing_a_note_runs_the_filing_tool_through_the_check(vault, recorded_rows):
    """service.file_note leaves one done vault_file_note row and sends the gateway its one POST."""
    result = await service.file_note(notes_vault.SOURCE)

    assert result["path"] == notes_vault.STORED["path"]
    assert [(r["tool"], r["status"]) for r in recorded_rows] == [(FILING_TOOL, "done")]
    assert vault.posted_bodies() == [notes_vault.FILE_BODY]


def test_only_the_tool_definition_posts_to_the_vault_file_route():
    """No file in app/ names the /vault/file route except the one that defines the tool."""
    found = {
        path.relative_to(APP_DIR).as_posix()
        for path in APP_DIR.rglob("*.py")
        if POSTS_TO_FILE_ROUTE.search(path.read_text(encoding="utf-8"))
    }
    assert found == {"agent/tools.py"}


@pytest.mark.parametrize(
    ("filing", "field", "sent"),
    [
        (replace(FILING, image_text="MILK 2.49"), "image_text", "MILK 2.49"),
        (replace(FILING, kind=None), "kind", ""),
    ],
)
async def test_the_filing_body_carries_image_text_and_sends_absent_kind_as_empty(
    monkeypatch, filing, field, sent
):
    """The filing tool's body keeps the image text and turns an absent kind into ""."""
    run = AsyncMock(return_value=SimpleNamespace(status="success", content="{}"))
    monkeypatch.setattr(service, "execute_tool", run)
    await service.file_under("a.md", filing)
    assert run.await_args.args[1][field] == sent
