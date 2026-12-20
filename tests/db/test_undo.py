"""Card 70957fff, slice 3: undo of a notes filing on Postgres, inverse call to digest."""

import asyncio
import json

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from app.config import settings
from app.notes import service
from app.record import store
from app.routers import approvals as approvals_router
from app.routers import notes as notes_router
from app.routers import record as record_router
from tests import notes_vault
from tests.notes_vault import FILED_HEADER, FILED_PATH, ORIGINAL, SOURCE, version_of

pytestmark = pytest.mark.real_record

FILING_TOOL = "vault_file_note"
UNDO_TOOL = "vault_unfile_note"
INSERT = (
    "INSERT INTO change_record (actor, interactive, tool, status, undo_of)"
    " VALUES ('console', true, 'vault_unfile_note', $2, $1) RETURNING id"
)
FILED_TEXT = FILED_HEADER.format(source=SOURCE) + ORIGINAL
RESTORED = {"path": SOURCE, "from": FILED_PATH, "version": version_of(ORIGINAL)}


@pytest.fixture
def recipes():
    from app.abilities import undo

    return undo


@pytest.fixture
def vault(monkeypatch):
    return notes_vault.install(monkeypatch, notes_vault.StatefulVault())


@pytest.fixture(autouse=True)
def standard_line(monkeypatch):
    monkeypatch.setattr(settings, "autonomy_line_strict", False)
    monkeypatch.setattr(settings, "api_key", "")
    monkeypatch.setattr(settings, "spend_alert_timezone", "America/New_York")


@pytest_asyncio.fixture
async def api(pool):
    app = FastAPI()
    app.include_router(record_router.router, prefix="/record")
    app.include_router(approvals_router.router, prefix="/approvals")
    app.include_router(notes_router.router, prefix="/notes")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


def _json(value):
    return json.loads(value) if isinstance(value, str) else value


async def _filed(pool) -> int:
    await service.file_note(SOURCE)
    return await pool.fetchval(
        "SELECT id FROM change_record WHERE tool = $1 AND status = 'done'", FILING_TOOL
    )


async def _undo(api, row_id: int) -> httpx.Response:
    return await api.post(f"/record/lines/record:{row_id}/undo")


async def _unfile_rows(pool) -> list:
    return await pool.fetch("SELECT * FROM change_record WHERE tool = $1 ORDER BY id", UNDO_TOOL)


async def _open_checked_row(pool, tool: str = FILING_TOOL) -> int:
    return await pool.fetchval(
        "INSERT INTO change_record (actor, interactive, tool, status)"
        " VALUES ('automation', false, $1, 'checked') RETURNING id",
        tool,
    )


async def _digest_lines(api) -> dict:
    body = (await api.get("/record/digest")).json()
    return {"lines": {line["id"]: line for line in body["lines"]}, "unreviewed": body["unreviewed"]}


async def test_a_done_filing_row_stores_its_inverse_call(pool, vault):
    row_id = await _filed(pool)

    stored = await pool.fetchval("SELECT undo FROM change_record WHERE id = $1", row_id)

    assert _json(stored) == {
        "tool": UNDO_TOOL,
        "args": {"path": FILED_PATH, "version": version_of(FILED_TEXT)},
    }


async def test_the_inverse_is_built_from_the_full_result_not_the_cut_summary(pool):
    row_id = await _open_checked_row(pool)
    result = {"path": FILED_PATH, "from": SOURCE, "reason": "x" * 500, "version": "f9"}

    await store.close_row(row_id, "done", json.dumps(result))

    row = await pool.fetchrow("SELECT * FROM change_record WHERE id = $1", row_id)
    assert len(row["result_summary"]) == store.SUMMARY_CHARS
    assert _json(row["undo"]) == {"tool": UNDO_TOOL, "args": {"path": FILED_PATH, "version": "f9"}}
    assert (row["target"], row["status"]) == (FILED_PATH, "done")
    assert FILED_PATH in row["effect"]


@pytest.mark.parametrize(
    ("status", "content"),
    [
        ("failed", "Error 409: the note changed"),
        ("done", json.dumps({"path": FILED_PATH})),
        ("done", json.dumps({"version": "f1"})),
        ("done", "not json at all"),
    ],
    ids=["failed-filing", "no-version", "no-path", "not-json"],
)
async def test_a_filing_that_failed_or_left_no_path_and_version_stores_no_undo(
    pool, status, content
):
    row_id = await _open_checked_row(pool)

    await store.close_row(row_id, status, content)

    row = await pool.fetchrow("SELECT status, undo FROM change_record WHERE id = $1", row_id)
    assert (row["status"], row["undo"]) == (status, None)


async def test_a_tool_with_no_recipe_stores_no_undo(pool):
    row_id = await _open_checked_row(pool, "create_task")

    await store.close_row(row_id, "done", json.dumps({"path": FILED_PATH, "version": "f1"}))

    row = await pool.fetchrow("SELECT status, undo FROM change_record WHERE id = $1", row_id)
    assert (row["status"], row["undo"]) == ("done", None)


async def test_a_recipe_that_raises_leaves_the_row_done_with_its_target_and_no_undo(
    pool, monkeypatch, recipes
):
    def broken(args, result):
        raise RuntimeError("recipe bug")

    monkeypatch.setitem(recipes.RECIPES, FILING_TOOL, broken)
    row_id = await _open_checked_row(pool)

    await store.close_row(row_id, "done", json.dumps({"path": FILED_PATH, "version": "f1"}))

    row = await pool.fetchrow("SELECT * FROM change_record WHERE id = $1", row_id)
    assert (row["status"], row["undo"]) == ("done", None)
    assert (row["target"], row["finished_at"] is not None) == (FILED_PATH, True)
    assert FILED_PATH in row["effect"]


async def test_the_route_un_files_once_and_a_second_tap_runs_nothing(pool, api, vault):
    row_id = await _filed(pool)
    assert vault.notes == {FILED_PATH: FILED_TEXT}

    first = await _undo(api, row_id)
    second = await _undo(api, row_id)

    assert first.status_code == 200
    assert {k: first.json()[k] for k in RESTORED} == RESTORED
    assert vault.notes == {SOURCE: ORIGINAL}
    assert second.status_code == 409
    assert "already undone" in second.json()["detail"].lower()
    assert len(vault.unfile_posts()) == 1
    [undone] = await _unfile_rows(pool)
    assert (undone["actor"], undone["status"], undone["interactive"]) == ("console", "done", True)
    assert (undone["undo_of"], undone["run_id"], undone["session_id"]) == (
        row_id,
        f"undo:{row_id}",
        None,
    )
    assert (undone["decision"], undone["class"]) == ("allow", "reversible")


async def test_a_failed_undo_leaves_the_row_undoable_and_a_retry_works(pool, api, vault):
    row_id = await _filed(pool)
    vault.notes[FILED_PATH] = FILED_TEXT + " edited"

    failed = await _undo(api, row_id)

    assert failed.status_code == 409
    assert "changed" in failed.json()["detail"].lower()
    assert vault.notes == {FILED_PATH: FILED_TEXT + " edited"}
    [row] = await _unfile_rows(pool)
    assert (row["status"], row["undo_of"]) == ("failed", row_id)
    assert (await _digest_lines(api))["lines"][f"record:{row_id}"]["undoable"] is True

    vault.notes[FILED_PATH] = FILED_TEXT
    retry = await _undo(api, row_id)

    assert retry.status_code == 200
    assert vault.notes == {SOURCE: ORIGINAL}
    assert [r["status"] for r in await _unfile_rows(pool)] == ["failed", "done"]


@pytest.mark.parametrize(
    ("status", "detail", "words"),
    [
        (409, "Homelab/a.md changed since it was filed", ("changed",)),
        (409, "inbox/a.md is taken now", ("taken",)),
        (409, "Homelab/a.md was re-filed by you since Sazed filed it", ("moved", "gone")),
        (403, "no note at Homelab/a.md", ("moved", "gone")),
    ],
    ids=["changed", "taken", "refiled", "gone"],
)
async def test_the_gateways_refusals_become_a_409_with_a_reason(
    pool, api, vault, status, detail, words
):
    row_id = await _filed(pool)
    vault.unfile_reply = httpx.Response(status, json={"detail": detail})

    resp = await _undo(api, row_id)

    assert resp.status_code == 409
    assert any(word in resp.json()["detail"].lower() for word in words)
    [row] = await _unfile_rows(pool)
    assert row["status"] == "failed"


async def test_the_inbox_name_taken_since_the_filing_is_a_409_and_changes_nothing(pool, api, vault):
    row_id = await _filed(pool)
    vault.notes[SOURCE] = "something new"

    resp = await _undo(api, row_id)

    assert resp.status_code == 409
    assert "taken" in resp.json()["detail"].lower()
    assert vault.notes == {FILED_PATH: FILED_TEXT, SOURCE: "something new"}


async def test_a_note_that_has_moved_on_is_a_409(pool, api, vault):
    row_id = await _filed(pool)
    del vault.notes[FILED_PATH]

    resp = await _undo(api, row_id)

    assert resp.status_code == 409
    detail = resp.json()["detail"].lower()
    assert "moved" in detail or "gone" in detail


async def test_an_undo_still_running_is_a_409_and_sends_nothing(pool, api, vault):
    row_id = await _filed(pool)
    await pool.fetchval(INSERT, row_id, "checked")

    resp = await _undo(api, row_id)

    assert resp.status_code == 409
    assert "running" in resp.json()["detail"].lower()
    assert vault.unfile_posts() == []


async def test_a_line_already_undone_by_a_done_unfile_row_is_a_409(pool, api, vault):
    row_id = await _filed(pool)
    await pool.fetchval(INSERT, row_id, "done")

    resp = await _undo(api, row_id)

    assert resp.status_code == 409
    assert "already undone" in resp.json()["detail"].lower()
    assert vault.unfile_posts() == []


async def test_two_taps_at_once_un_file_once_and_the_loser_is_a_409_not_an_outage(pool, api, vault):
    row_id = await _filed(pool)

    first, second = await asyncio.gather(_undo(api, row_id), _undo(api, row_id))

    assert sorted([first.status_code, second.status_code]) == [200, 409]
    loser = first if first.status_code == 409 else second
    detail = loser.json()["detail"].lower()
    assert "already undone" in detail or "running" in detail
    assert len(vault.unfile_posts()) == 1
    assert vault.notes == {SOURCE: ORIGINAL}


async def test_a_line_that_does_not_exist_is_a_404(api):
    assert (await _undo(api, 987654)).status_code == 404


@pytest.mark.parametrize(
    ("tool", "status"),
    [("create_task", "done"), (FILING_TOOL, "failed")],
    ids=["no-undo-stored", "failed-filing"],
)
async def test_a_line_with_no_undo_is_a_422(pool, api, vault, tool, status):
    row_id = await pool.fetchval(
        "INSERT INTO change_record (actor, interactive, tool, status)"
        " VALUES ('automation', false, $1, $2) RETURNING id",
        tool,
        status,
    )

    resp = await _undo(api, row_id)

    assert resp.status_code == 422
    assert vault.unfile_posts() == []


async def test_undo_on_an_approved_filing_uses_the_release_row(pool, api, vault, monkeypatch):
    monkeypatch.setattr(settings, "autonomy_line_strict", True)
    with pytest.raises(service.FilingHeld) as held:
        await service.file_note(SOURCE)
    approval_id = held.value.approval_id
    approved = await api.post(f"/approvals/{approval_id}/approve")
    assert approved.status_code == 200
    monkeypatch.setattr(settings, "autonomy_line_strict", False)
    held_row, release_row = await pool.fetch(
        "SELECT * FROM change_record WHERE approval_id = $1 ORDER BY id", approval_id
    )
    assert (held_row["status"], release_row["status"]) == ("released", "done")
    assert held_row["undo"] is None
    assert _json(release_row["undo"])["tool"] == UNDO_TOOL

    resp = await _undo(api, held_row["id"])

    assert resp.status_code == 200
    assert vault.notes == {SOURCE: ORIGINAL}
    [undone] = await _unfile_rows(pool)
    assert undone["undo_of"] == release_row["id"]
    again = await _undo(api, held_row["id"])
    assert again.status_code == 409


async def test_a_held_undo_answers_202_and_runs_on_approve(pool, api, vault, monkeypatch):
    row_id = await _filed(pool)
    monkeypatch.setattr(settings, "autonomy_line_strict", True)

    resp = await _undo(api, row_id)

    assert resp.status_code == 202
    approval_id = resp.json()["approval_id"]
    assert vault.unfile_posts() == []
    payload = _json(
        await pool.fetchval("SELECT payload FROM approvals WHERE id = $1::uuid", approval_id)
    )
    assert (payload["tool"], payload["actor"], payload["undo_of"]) == (UNDO_TOOL, "console", row_id)

    approved = await api.post(f"/approvals/{approval_id}/approve")

    assert approved.status_code == 200
    assert approved.json()["released"]["status"] == "success"
    assert vault.notes == {SOURCE: ORIGINAL}
    done = await pool.fetch(
        "SELECT * FROM change_record WHERE tool = $1 AND status = 'done'", UNDO_TOOL
    )
    assert [(r["undo_of"], r["approval_id"], r["actor"]) for r in done] == [
        (row_id, approval_id, "console")
    ]


async def test_the_digest_offers_undo_on_a_filing_and_takes_it_back_once_done(pool, api, vault):
    row_id = await _filed(pool)
    line_id = f"record:{row_id}"

    before = await _digest_lines(api)

    assert before["lines"][line_id]["undoable"] is True
    assert before["lines"][line_id]["outcome"] == "done"
    assert before["unreviewed"] == 1

    await _undo(api, row_id)
    after = await _digest_lines(api)

    assert list(after["lines"]) == [line_id]
    assert (after["lines"][line_id]["outcome"], after["lines"][line_id]["undoable"]) == (
        "undone",
        False,
    )
    assert after["lines"][line_id]["verdict"] is None
    assert after["unreviewed"] == 0


async def test_a_filing_with_an_undo_still_running_is_not_undoable_in_the_digest(pool, api, vault):
    row_id = await _filed(pool)
    await pool.fetchval(INSERT, row_id, "checked")

    lines = (await _digest_lines(api))["lines"]

    assert lines[f"record:{row_id}"]["undoable"] is False


async def test_a_done_call_with_no_undo_is_not_undoable_in_the_digest(pool, api):
    row_id = await pool.fetchval(
        "INSERT INTO change_record (actor, run_id, interactive, tool, status)"
        " VALUES ('automation', 'run-1', false, 'create_task', 'done') RETURNING id"
    )

    lines = (await _digest_lines(api))["lines"]

    assert lines[f"record:{row_id}"]["undoable"] is False


async def test_an_approved_filing_line_is_undoable_and_then_undone_in_the_digest(
    pool, api, vault, monkeypatch
):
    monkeypatch.setattr(settings, "autonomy_line_strict", True)
    with pytest.raises(service.FilingHeld) as held:
        await service.file_note(SOURCE)
    await api.post(f"/approvals/{held.value.approval_id}/approve")
    monkeypatch.setattr(settings, "autonomy_line_strict", False)
    held_row = await pool.fetchrow(
        "SELECT id FROM change_record WHERE approval_id = $1 AND status = 'released'",
        held.value.approval_id,
    )
    line_id = f"record:{held_row['id']}"

    before = (await _digest_lines(api))["lines"][line_id]
    await _undo(api, held_row["id"])
    after = (await _digest_lines(api))["lines"][line_id]

    assert (before["outcome"], before["undoable"]) == ("approved", True)
    assert (after["outcome"], after["undoable"]) == ("undone", False)


async def test_an_undo_row_is_never_a_digest_line(pool, api, vault):
    row_id = await _filed(pool)
    await _undo(api, row_id)

    lines = (await _digest_lines(api))["lines"]

    assert [line["tool"] for line in lines.values()] == [FILING_TOOL]


async def test_the_sweep_leaves_an_undone_note_alone_until_it_is_edited(pool, api, vault):
    row_id = await _filed(pool)
    await _undo(api, row_id)

    quiet = await service.sweep_once()

    assert quiet["filed"] == []
    assert quiet["failed"] == 0
    assert vault.notes == {SOURCE: ORIGINAL}
    assert len(vault.posts()) == 1

    vault.notes[SOURCE] = ORIGINAL + " and the router"
    refiled = await service.sweep_once()

    assert [f["from"] for f in refiled["filed"]] == [SOURCE]
    assert len(vault.posts()) == 2
    assert SOURCE not in vault.notes


async def test_the_sweep_files_other_notes_while_it_skips_the_undone_one(pool, api, vault):
    row_id = await _filed(pool)
    await _undo(api, row_id)
    vault.notes["inbox/b.md"] = "buy milk"

    result = await service.sweep_once()

    assert [f["from"] for f in result["filed"]] == ["inbox/b.md"]
    assert SOURCE in vault.notes


async def test_a_request_to_file_an_undone_note_still_files_it(pool, api, vault):
    row_id = await _filed(pool)
    await _undo(api, row_id)

    resp = await api.post("/notes/file", json={"path": SOURCE})

    assert resp.status_code == 200
    assert len(vault.posts()) == 2
    assert SOURCE not in vault.notes


async def test_the_sweep_files_a_note_under_the_name_of_a_filing_whose_undo_failed(
    pool, api, vault
):
    row_id = await _filed(pool)
    vault.notes[FILED_PATH] = FILED_TEXT + " edited"
    assert (await _undo(api, row_id)).status_code == 409
    vault.notes[SOURCE] = "a different note under the same name"

    result = await service.sweep_once()

    assert [f["from"] for f in result["filed"]] == [SOURCE]


LONG_SOURCE = "inbox/" + "n" * 150 + ".md"
LONG_UNFILED = json.dumps(
    {
        "path": "inbox/" + "é" * 60 + ".md",
        "from": "Homelab/" + "é" * 60 + ".md",
        "version": "r1",
    }
)
SEED_UNFILE = (
    "INSERT INTO change_record (actor, interactive, tool, status, target, target_version)"
    " VALUES ('console', true, $1, $2, $3, $4)"
)


async def _open_checked_unfile_row(pool) -> int:
    return await pool.fetchval(
        "INSERT INTO change_record (actor, interactive, tool, status, undo_of)"
        " VALUES ('console', true, $1, 'checked', NULL) RETURNING id",
        UNDO_TOOL,
    )


async def test_closing_a_done_unfile_row_sets_target_version_and_effect_from_the_full_result(pool):
    row_id = await _open_checked_unfile_row(pool)
    restored = json.loads(LONG_UNFILED)
    assert len(LONG_UNFILED) > store.SUMMARY_CHARS

    await store.close_row(row_id, "done", LONG_UNFILED)

    row = await pool.fetchrow("SELECT * FROM change_record WHERE id = $1", row_id)
    assert len(row["result_summary"]) == store.SUMMARY_CHARS
    assert row["status"] == "done"
    assert row["target"] == restored["path"]
    assert row["target_version"] == "r1"
    assert row["effect"] == f"unfiled note {restored['path']}"
    assert row["undo"] is None


async def test_closing_a_short_done_unfile_row_sets_the_same_columns(pool):
    row_id = await _open_checked_unfile_row(pool)

    await store.close_row(row_id, "done", json.dumps(RESTORED))

    row = await pool.fetchrow("SELECT * FROM change_record WHERE id = $1", row_id)
    assert (row["target"], row["target_version"]) == (SOURCE, version_of(ORIGINAL))
    assert row["effect"] == f"unfiled note {SOURCE}"


@pytest.mark.parametrize(
    ("status", "content"),
    [("failed", "Error 409: x changed since it was filed"), ("done", "not json at all")],
    ids=["failed", "not-json"],
)
async def test_a_failed_or_unreadable_unfile_row_has_no_target_or_version(pool, status, content):
    row_id = await _open_checked_unfile_row(pool)

    await store.close_row(row_id, status, content)

    row = await pool.fetchrow("SELECT * FROM change_record WHERE id = $1", row_id)
    assert (row["status"], row["target"], row["target_version"]) == (status, None, None)


async def test_a_done_filing_row_has_no_target_version(pool, vault):
    row_id = await _filed(pool)

    row = await pool.fetchrow(
        "SELECT target, target_version FROM change_record WHERE id = $1", row_id
    )

    assert (row["target"], row["target_version"]) == (FILED_PATH, None)


async def test_undone_notes_gives_the_newest_done_version_of_each_asked_path_and_nothing_else(pool):
    for tool, status, target, version in [
        (UNDO_TOOL, "done", "inbox/a.md", "v1"),
        (UNDO_TOOL, "done", "inbox/a.md", "v2"),
        (UNDO_TOOL, "failed", "inbox/a.md", "v3"),
        (UNDO_TOOL, "done", "inbox/b.md", "vb"),
        (UNDO_TOOL, "done", "inbox/c.md", "vc"),
        (FILING_TOOL, "done", "inbox/d.md", "vd"),
    ]:
        await pool.execute(SEED_UNFILE, tool, status, target, version)

    found = await store.undone_notes(["inbox/a.md", "inbox/c.md", "inbox/d.md", "inbox/e.md"])

    assert found == {"inbox/a.md": "v2", "inbox/c.md": "vc"}
    assert await store.undone_notes([]) == {}


async def test_the_sweep_skips_an_undone_note_whose_unfile_result_was_cut_at_300_characters(
    pool, api, monkeypatch
):
    vault = notes_vault.install(monkeypatch, notes_vault.StatefulVault({LONG_SOURCE: ORIGINAL}))
    await service.file_note(LONG_SOURCE)
    row_id = await pool.fetchval(
        "SELECT id FROM change_record WHERE tool = $1 AND status = 'done'", FILING_TOOL
    )
    assert (await _undo(api, row_id)).status_code == 200
    [undone] = await _unfile_rows(pool)
    assert len(undone["result_summary"]) == store.SUMMARY_CHARS
    assert (undone["target"], undone["status"]) == (LONG_SOURCE, "done")

    quiet = await service.sweep_once()

    assert quiet["filed"] == []
    assert quiet["failed"] == 0
    assert vault.notes == {LONG_SOURCE: ORIGINAL}
    assert len(vault.posts()) == 1

    vault.notes[LONG_SOURCE] = ORIGINAL + " and the router"
    refiled = await service.sweep_once()

    assert [f["from"] for f in refiled["filed"]] == [LONG_SOURCE]


async def test_the_sweep_still_skips_an_undone_note_after_more_than_200_later_unfile_rows(
    pool, api, vault
):
    row_id = await _filed(pool)
    await _undo(api, row_id)
    await pool.execute(
        "INSERT INTO change_record (actor, interactive, tool, status, target, target_version)"
        " SELECT 'console', true, $1::text, 'done', 'inbox/other-' || g || '.md', 'v' || g"
        " FROM generate_series(1, 250) AS g",
        UNDO_TOOL,
    )

    quiet = await service.sweep_once()

    assert quiet["filed"] == []
    assert vault.notes == {SOURCE: ORIGINAL}
    assert len(vault.posts()) == 1


async def test_approving_a_held_undo_after_a_direct_undo_settles_once_and_runs_nothing_twice(
    pool, api, vault, monkeypatch
):
    row_id = await _filed(pool)
    monkeypatch.setattr(settings, "autonomy_line_strict", True)
    held = await _undo(api, row_id)
    assert held.status_code == 202
    approval_id = held.json()["approval_id"]
    monkeypatch.setattr(settings, "autonomy_line_strict", False)
    assert (await _undo(api, row_id)).status_code == 200

    await api.post(f"/approvals/{approval_id}/approve")

    status = await pool.fetchval("SELECT status FROM approvals WHERE id = $1::uuid", approval_id)
    assert status == "approved"
    assert (await api.post(f"/approvals/{approval_id}/approve")).status_code == 409
    assert [
        r["status"]
        for r in await pool.fetch(
            "SELECT status FROM change_record WHERE tool = $1 ORDER BY status", UNDO_TOOL
        )
    ] == ["done", "released"]
    assert len(vault.unfile_posts()) == 1
    assert vault.notes == {SOURCE: ORIGINAL}


async def test_the_reaper_leaves_an_already_undone_approval_settled(pool, api, vault, monkeypatch):
    from app.agents import approvals as approvals_module

    row_id = await _filed(pool)
    monkeypatch.setattr(settings, "autonomy_line_strict", True)
    approval_id = (await _undo(api, row_id)).json()["approval_id"]
    monkeypatch.setattr(settings, "autonomy_line_strict", False)
    assert (await _undo(api, row_id)).status_code == 200
    await api.post(f"/approvals/{approval_id}/approve")

    await approvals_module.recover_stranded(0)

    approval = await pool.fetchrow(
        "SELECT status, consumed_at FROM approvals WHERE id = $1::uuid", approval_id
    )
    assert approval["status"] == "approved"
    assert approval["consumed_at"] is not None
    held = await pool.fetchval(
        "SELECT status FROM change_record WHERE approval_id = $1 AND status = 'held'",
        approval_id,
    )
    assert held is None


def _lose_the_precheck(monkeypatch, pool, winner_then_fails: bool = False) -> None:
    """Hide the live un-file from the route until it runs the undo, so the tap reaches the index."""
    real_live, real_execute = store.live_undo, record_router.execute_tool
    started = []

    async def execute_tool(*args, **kwargs):
        started.append(True)
        return await real_execute(*args, **kwargs)

    async def live_undo(row_id):
        if not started:
            return None
        if winner_then_fails:
            await pool.execute(
                "UPDATE change_record SET status = 'failed' WHERE undo_of = $1", row_id
            )
        return await real_live(row_id)

    monkeypatch.setattr(record_router, "execute_tool", execute_tool)
    monkeypatch.setattr(store, "live_undo", live_undo)


@pytest.mark.parametrize(
    ("winner", "fails", "detail"),
    [
        ("done", False, "already undone"),
        ("checked", False, "an undo is still running"),
        ("checked", True, "an undo is still running"),
    ],
    ids=["winner-done", "winner-running", "winner-failed"],
)
async def test_the_loser_of_the_index_race_is_a_409_and_sends_nothing(
    pool, api, vault, monkeypatch, winner, fails, detail
):
    row_id = await _filed(pool)
    await pool.fetchval(INSERT, row_id, winner)
    _lose_the_precheck(monkeypatch, pool, fails)

    resp = await _undo(api, row_id)

    assert resp.status_code == 409
    assert resp.json()["detail"] == detail
    assert vault.unfile_posts() == []
    assert len(await _unfile_rows(pool)) == 1


async def test_an_approved_filing_whose_release_row_is_still_checked_is_a_409(
    pool, api, vault, monkeypatch
):
    monkeypatch.setattr(settings, "autonomy_line_strict", True)
    with pytest.raises(service.FilingHeld) as held:
        await service.file_note(SOURCE)
    assert (await api.post(f"/approvals/{held.value.approval_id}/approve")).status_code == 200
    monkeypatch.setattr(settings, "autonomy_line_strict", False)
    held_row, release_row = await pool.fetch(
        "SELECT * FROM change_record WHERE approval_id = $1 ORDER BY id", held.value.approval_id
    )
    await pool.execute(
        "UPDATE change_record SET status = 'checked', finished_at = NULL WHERE id = $1",
        release_row["id"],
    )

    resp = await _undo(api, held_row["id"])

    assert resp.status_code == 409
    assert "filing is still running" in resp.json()["detail"].lower()
    assert vault.unfile_posts() == []


async def test_a_note_filed_without_an_archive_copy_is_a_422_that_stays_in_the_digest(
    pool, api, vault
):
    row_id = await _filed(pool)
    reason = "Homelab/a.md was not filed with an archive copy"
    vault.unfile_reply = httpx.Response(400, json={"detail": reason})

    resp = await _undo(api, row_id)

    assert resp.status_code == 422
    assert reason in resp.json()["detail"]
    [row] = await _unfile_rows(pool)
    assert (row["status"], row["undo_of"]) == ("failed", row_id)
    assert (await _digest_lines(api))["lines"][f"record:{row_id}"]["undoable"] is True
