"""change_record's target, effect, undo link and level (migration 053) on Postgres."""

import pytest

from app.notes import service
from app.record import store as record_store
from tests import notes_vault

pytestmark = pytest.mark.real_record

INSERT = (
    "INSERT INTO change_record (actor, interactive, tool, status, target, effect, undo_of, level)"
    " VALUES ('chat', true, 'vault_file_note', 'done', $1, $2, $3, $4) RETURNING id"
)


@pytest.fixture
def vault(monkeypatch):
    return notes_vault.install(monkeypatch)


async def test_a_row_round_trips_target_effect_undo_link_and_level(pool):
    filed = await pool.fetchval(
        INSERT, "Homelab/a.md", "filed note Homelab/a.md", None, "reversible"
    )
    undone = await pool.fetchval(
        INSERT, "inbox/a.md", "put note inbox/a.md back", filed, "reversible"
    )

    first = await pool.fetchrow("SELECT * FROM change_record WHERE id = $1", filed)
    second = await pool.fetchrow("SELECT * FROM change_record WHERE id = $1", undone)

    assert (first["target"], first["effect"], first["undo_of"], first["level"]) == (
        "Homelab/a.md",
        "filed note Homelab/a.md",
        None,
        "reversible",
    )
    assert (second["target"], second["effect"], second["undo_of"]) == (
        "inbox/a.md",
        "put note inbox/a.md back",
        filed,
    )


async def test_a_row_written_without_the_new_columns_leaves_them_null(pool):
    row_id = await pool.fetchval(
        "INSERT INTO change_record (actor, interactive, tool, status)"
        " VALUES ('chat', true, 'create_task', 'done') RETURNING id"
    )

    row = await pool.fetchrow("SELECT * FROM change_record WHERE id = $1", row_id)

    assert (row["target"], row["effect"], row["undo_of"], row["level"]) == (None,) * 4


async def test_a_filed_note_row_carries_its_target_effect_and_level(pool, vault):
    """Filing through the service records where the note went, what happened, and no undo."""
    await service.file_note(notes_vault.SOURCE)

    [row] = await pool.fetch("SELECT * FROM change_record WHERE tool = 'vault_file_note'")
    stored = notes_vault.STORED["path"]
    assert row["status"] == "done"
    assert row["target"] == stored
    assert stored in row["effect"]
    assert len(row["effect"]) <= 200
    assert row["undo_of"] is None
    assert isinstance(row["level"], str)
    assert row["level"] != ""


@pytest.mark.parametrize(
    ("tool", "status", "summary"),
    [
        ("create_task", "done", '{"path": "Homelab/a.md"}'),
        ("create_task", "failed", "Error 500: boom"),
        ("vault_file_note", "failed", "Error 409: the note changed"),
    ],
    ids=["other-tool-done", "other-tool-failed", "filing-failed"],
)
async def test_closing_a_row_keeps_the_target_and_effect_set_when_it_opened(
    pool, tool, status, summary
):
    """close_row writes the outcome only: a target and effect set at open time survive it."""
    row_id = await pool.fetchval(
        "INSERT INTO change_record (actor, interactive, tool, status, target, effect)"
        " VALUES ('chat', true, $1, 'checked', 'list-1', 'added a task') RETURNING id",
        tool,
    )

    await record_store.close_row(row_id, status, summary)

    row = await pool.fetchrow("SELECT * FROM change_record WHERE id = $1", row_id)
    assert row["status"] == status
    assert (row["target"], row["effect"]) == ("list-1", "added a task")
