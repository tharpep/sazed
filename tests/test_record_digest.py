"""Card e0672284: the daily digest of what Sazed did on its own, built from the change record."""

import re
import typing
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.config import settings
from app.dependencies import verify_api_key
from app.migrations import _discover
from app.record import digest as digest_module
from app.record import store
from app.routers import record as record_router

ET = ZoneInfo("America/New_York")
START = datetime(2026, 12, 9, 5, tzinfo=UTC)
END = datetime(2026, 12, 11, 5, tzinfo=UTC)
NOON = datetime(2026, 12, 10, 14, 14, 3, tzinfo=UTC)
FILED = "filed note Thor Pro/2026-12-10 grocery list.md"
RUN_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
LINE_KEYS = {
    "id",
    "kind",
    "at",
    "who",
    "tool",
    "effect",
    "target",
    "outcome",
    "detail",
    "verdict",
    "undoable",
}


@pytest.fixture
def digest():
    return digest_module


def _migration_054() -> str:
    found = [path for version, _, path in _discover() if version == 54]
    assert found, "no migration 054 (054_record_verdicts.sql)"
    return found[0].read_text(encoding="utf-8")


def _flat(sql: str) -> str:
    return " ".join(sql.split())


def _row(row_id: int, **fields) -> dict:
    """A change_record row as the digest read returns it, defaulting to a filer filing."""
    return {
        "id": row_id,
        "at": NOON,
        "actor": "automation",
        "run_id": "notes-filer",
        "approval_id": None,
        "tool": "vault_file_note",
        "decision": "allow",
        "reason": None,
        "status": "done",
        "result_summary": None,
        "effect": FILED,
        "target": "Thor Pro/2026-12-10 grocery list.md",
        "verdict": None,
        "automation_name": None,
        "undo": False,
        "undo_of": False,
        **fields,
    }


def _run(status: str = "error", **fields) -> dict:
    """An automation_runs row as the digest's run read returns it."""
    return {
        "id": RUN_ID,
        "automation_id": uuid.UUID("22222222-2222-2222-2222-222222222222"),
        "name": "Morning brief",
        "status": status,
        "error": "RuntimeError: gateway returned 502: Bad Gateway",
        "at": NOON,
        "verdict": None,
        **fields,
    }


def _build(digest, records=(), runs=()):
    return digest.build(
        list(records), list(runs), start=START, end=END, timezone="America/New_York"
    )


def test_migration_054_adds_verdict_columns_it_can_add_twice():
    sql = _migration_054()

    for table, column in [
        ("change_record", "verdict"),
        ("change_record", "verdict_at"),
        ("automation_runs", "verdict"),
        ("automation_runs", "verdict_at"),
    ]:
        pattern = rf"ALTER\s+TABLE\s+{table}\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+{column}\s"
        assert re.search(pattern, sql, re.IGNORECASE), f"{table}.{column}"
    checks = re.findall(r"CHECK\s*\(\s*verdict\s+IN\s*\(([^)]*)\)\s*\)", sql, re.IGNORECASE)
    assert [c.strip() for c in checks] == ["'fine'", "'fine'"]
    assert not re.search(r"\bdrop\b", sql, re.IGNORECASE)


def test_migration_054_indexes_the_record_by_time():
    sql = _migration_054()

    assert re.search(
        r"CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+\w+\s+ON\s+change_record\s*\(\s*at\s*\)",
        sql,
        re.IGNORECASE,
    )


def test_migration_054_indexes_the_runs_by_session():
    sql = _migration_054()

    assert re.search(
        r"CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+\w+\s+ON\s+automation_runs\s*\(\s*session_id\s*\)",
        sql,
        re.IGNORECASE,
    )


def test_migration_054_indexes_the_record_by_approval():
    sql = _migration_054()

    assert re.search(
        r"CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+\w+\s+ON\s+change_record\s*\(\s*approval_id\s*\)",
        sql,
        re.IGNORECASE,
    )


def test_the_window_is_local_midnight_to_midnight(digest):
    now = datetime(2026, 12, 10, 3, 30, tzinfo=UTC)

    start, end = digest.window(now, 1, ET)

    assert (start, end) == (
        datetime(2026, 12, 9, 5, tzinfo=UTC),
        datetime(2026, 12, 10, 5, tzinfo=UTC),
    )


def test_two_days_start_at_yesterdays_local_midnight(digest):
    now = datetime(2026, 12, 10, 3, 30, tzinfo=UTC)

    start, end = digest.window(now, 2, ET)

    assert (start, end) == (
        datetime(2026, 12, 8, 5, tzinfo=UTC),
        datetime(2026, 12, 10, 5, tzinfo=UTC),
    )


def test_a_dst_day_is_23_hours_long(digest):
    now = datetime(2027, 3, 14, 18, 0, tzinfo=UTC)

    start, end = digest.window(now, 1, ET)

    assert end.astimezone(UTC) - start.astimezone(UTC) == timedelta(hours=23)
    assert start == datetime(2027, 3, 14, 5, tzinfo=UTC)


def test_a_filer_filing_is_a_did_line_named_by_the_notes_filer(digest):
    result = _build(digest, [_row(812)])

    [line] = result.lines
    assert (line.id, line.kind, line.who, line.tool, line.outcome) == (
        "record:812",
        "did",
        "Notes filer",
        "vault_file_note",
        "done",
    )
    assert (line.effect, line.target) == (FILED, "Thor Pro/2026-12-10 grocery list.md")
    assert (line.at, line.detail, line.verdict) == (NOON, None, None)


@pytest.mark.parametrize(
    ("row", "who"),
    [
        (_row(1, actor="think", run_id="run-9", tool="create_task"), "Think mode"),
        (
            _row(1, run_id=str(RUN_ID), tool="create_task", automation_name="Weekly map check"),
            "Weekly map check",
        ),
        (_row(1, run_id=None, tool="create_task"), "An automation"),
    ],
    ids=["think", "named-automation", "unmatched-automation"],
)
def test_a_line_is_named_by_who_ran_it(digest, row, who):
    [line] = _build(digest, [row]).lines

    assert line.who == who


def test_a_released_call_is_one_asked_line_not_a_did_line(digest):
    held = _row(10, status="released", approval_id="ap-1", tool="restart_container", effect=None)
    release = _row(11, status="done", approval_id="ap-1", tool="restart_container", effect=None)

    result = _build(digest, [held, release])

    [line] = result.lines
    assert (line.id, line.kind, line.outcome) == ("record:10", "asked", "approved")
    assert result.unreviewed == 1


@pytest.mark.parametrize("release_status", ["failed", "interrupted"])
def test_a_release_that_failed_reads_approved_failed(digest, release_status):
    held = _row(10, status="released", approval_id="ap-1", tool="restart_container")
    release = _row(11, status=release_status, approval_id="ap-1", tool="restart_container")

    [line] = _build(digest, [held, release]).lines

    assert (line.kind, line.outcome) == ("asked", "approved_failed")


@pytest.mark.parametrize("newest_first", [True, False], ids=["newest-first", "oldest-first"])
@pytest.mark.parametrize(
    ("older", "newer", "outcome"),
    [("failed", "done", "approved"), ("done", "interrupted", "approved_failed")],
)
def test_the_newest_release_row_decides_the_outcome(digest, older, newer, outcome, newest_first):
    held = _row(10, status="released", approval_id="ap-1", tool="restart_container", at=START)
    first = _row(11, status=older, approval_id="ap-1", tool="restart_container", at=NOON)
    second = _row(
        12, status=newer, approval_id="ap-1", tool="restart_container", at=NOON + timedelta(hours=1)
    )
    releases = [second, first] if newest_first else [first, second]

    [line] = _build(digest, [*releases, held]).lines

    assert (line.id, line.outcome) == ("record:10", outcome)


@pytest.mark.parametrize("status", ["denied", "expired"])
def test_a_denied_or_expired_ask_reads_as_itself(digest, status):
    held = _row(10, status=status, approval_id="ap-1", tool="restart_container")

    [line] = _build(digest, [held]).lines

    assert (line.kind, line.outcome) == ("asked", status)


def test_a_held_call_is_waiting_and_not_unreviewed(digest):
    held = _row(10, status="held", approval_id="ap-1", tool="restart_container")

    result = _build(digest, [held])

    [line] = result.lines
    assert (line.kind, line.outcome) == ("asked", "waiting")
    assert result.unreviewed == 0


def test_a_blocked_call_is_a_failed_line_that_reads_refused(digest):
    blocked = _row(
        20,
        status="failed",
        decision="block",
        reason="think mode may not send to the phone",
        tool="send_to_device",
        effect=None,
        target=None,
        run_id=None,
        actor="think",
    )

    [line] = _build(digest, [blocked]).lines

    assert (line.kind, line.outcome) == ("failed", "refused")
    assert line.detail == "think mode may not send to the phone"


def test_a_failed_call_carries_the_first_line_of_its_result_cut_to_200_characters(digest):
    failed = _row(21, status="failed", tool="create_task", result_summary="boom\nat line 2")
    long = _row(22, status="failed", tool="create_task", result_summary="x" * 300)

    lines = {line.id: line for line in _build(digest, [failed, long]).lines}

    assert (lines["record:21"].kind, lines["record:21"].outcome) == ("failed", "failed")
    assert lines["record:21"].detail == "boom"
    assert lines["record:22"].detail == "x" * 200


def test_an_interrupted_call_reads_interrupted(digest):
    row = _row(23, status="interrupted", tool="create_task", result_summary="the process stopped")

    [line] = _build(digest, [row]).lines

    assert (line.kind, line.outcome) == ("failed", "interrupted")


def test_a_failed_run_with_no_record_row_is_a_failed_line(digest):
    run = _run(error="RuntimeError: gateway returned 502: Bad Gateway\nTraceback (most recent)")

    [line] = _build(digest, runs=[run]).lines

    assert (line.id, line.kind, line.who, line.tool) == (
        f"run:{RUN_ID}",
        "failed",
        "Morning brief",
        None,
    )
    assert (line.outcome, line.at) == ("error", NOON)
    assert line.detail == "RuntimeError: gateway returned 502: Bad Gateway"


def test_a_missed_run_reads_missed(digest):
    [line] = _build(digest, runs=[_run("missed", error=None)]).lines

    assert (line.kind, line.outcome, line.who) == ("failed", "missed", "Morning brief")


def test_a_failed_row_of_a_failed_run_folds_into_the_run(digest):
    row = _row(
        30,
        tool="gateway_call",
        status="failed",
        run_id=str(RUN_ID),
        automation_name="Morning brief",
        effect=None,
        target=None,
    )

    result = _build(digest, [row], [_run()])

    assert [line.id for line in result.lines] == [f"run:{RUN_ID}"]


def test_a_failed_row_of_another_run_is_not_folded(digest):
    row = _row(30, tool="gateway_call", status="failed", run_id=str(uuid.uuid4()))

    result = _build(digest, [row], [_run()])

    assert sorted(line.id for line in result.lines) == ["record:30", f"run:{RUN_ID}"]


def test_a_day_with_filings_and_one_failed_run_lists_both(digest):
    first = _row(1, at=NOON - timedelta(hours=2))
    second = _row(2, at=NOON - timedelta(hours=1))
    run = _run()

    result = _build(digest, [first, second], [run])

    assert [(line.id, line.kind) for line in result.lines] == [
        (f"run:{RUN_ID}", "failed"),
        ("record:2", "did"),
        ("record:1", "did"),
    ]
    assert (result.unreviewed, result.omitted) == (3, 0)


def test_a_line_with_a_verdict_is_not_unreviewed(digest):
    result = _build(digest, [_row(1, verdict="fine"), _row(2)], [_run(verdict="fine")])

    assert [line.verdict for line in result.lines].count("fine") == 2
    assert result.unreviewed == 1


def test_the_digest_carries_its_window_and_timezone(digest):
    result = _build(digest)

    assert (result.timezone, result.start, result.end) == ("America/New_York", START, END)
    assert (result.lines, result.unreviewed, result.omitted) == ([], 0, 0)


def test_lines_are_newest_first_and_capped_with_omitted(digest):
    rows = [_row(i, at=START + timedelta(minutes=i)) for i in range(1, 202)]

    result = _build(digest, rows)

    assert len(result.lines) == 200
    assert result.omitted == 1
    assert result.lines[0].id == "record:201"
    assert result.lines[-1].id == "record:2"
    assert [line.at for line in result.lines] == sorted((x.at for x in result.lines), reverse=True)


class SqlLog:
    """A pool that answers nothing and keeps every statement it was sent."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple]] = []

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        return []

    async def fetchrow(self, sql, *args):
        self.calls.append((sql, args))

    async def fetchval(self, sql, *args):
        self.calls.append((sql, args))

    async def execute(self, sql, *args):
        self.calls.append((sql, args))
        return "UPDATE 0"

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        yield

    def statements(self, *needles: str) -> list[tuple[str, tuple]]:
        return [
            (_flat(sql), args)
            for sql, args in self.calls
            if all(n.lower() in _flat(sql).lower() for n in needles)
        ]


@pytest.fixture
def sql_log(monkeypatch) -> SqlLog:
    log = SqlLog()
    monkeypatch.setattr(store, "get_pool", lambda: log)
    return log


async def test_the_digest_reads_only_unattended_non_read_rows_in_the_window(sql_log):
    await store.digest_records(START, END)

    reads = sql_log.statements("change_record")
    sql = " ".join(text for text, _ in reads)
    assert "actor IN ('automation', 'think')" in sql
    assert "class IS DISTINCT FROM 'read'" in sql
    assert "$1" in sql and "$2" in sql
    assert reads[0][1][:2] == (START, END)


async def test_the_run_read_takes_failed_and_missed_runs_in_the_window(sql_log):
    await store.digest_runs(START, END)

    reads = sql_log.statements("automation_runs")
    sql = " ".join(text for text, _ in reads)
    assert "status IN ('error', 'missed')" in sql
    assert "$1" in sql and "$2" in sql
    assert reads[0][1][:2] == (START, END)


async def test_the_verdict_update_uses_the_digest_line_filter(sql_log):
    await store.digest_records(START, END)
    read = " ".join(text for text, _ in sql_log.statements("change_record"))
    sql_log.calls.clear()
    await store.mark_fine("record", 812)

    [(update, args)] = sql_log.statements("update change_record", "verdict")
    line = _flat(store.DIGEST_LINE)
    assert line in read
    assert line in update
    assert "status <> 'held'" in update
    assert "verdict IS NULL" in update
    assert 812 in args


async def test_marking_a_run_line_fine_updates_the_run(sql_log):
    await store.mark_fine("run", RUN_ID)

    [(update, args)] = sql_log.statements("update automation_runs", "verdict")
    assert "status IN ('error', 'missed')" in update
    assert "change_record" not in update
    assert RUN_ID in args
    assert sql_log.statements("update change_record") == []


class OrphanPool:
    """A pool whose update matches nothing and whose follow-up read finds an unmarked row."""

    def __init__(self) -> None:
        self.seen = {"status": "done", "verdict": None, "verdict_at": None}

    async def fetchval(self, sql, *args):
        return None

    async def fetchrow(self, sql, *args):
        return self.seen

    async def fetch(self, sql, *args):
        return [self.seen]


@pytest.mark.parametrize(("kind", "key"), [("record", 5), ("run", RUN_ID)])
async def test_an_update_that_matched_nothing_never_reads_back_as_already(monkeypatch, kind, key):
    monkeypatch.setattr(store, "get_pool", lambda: OrphanPool())

    assert await store.mark_fine(kind, key) == ("missing", None)


def test_the_route_answers_404_not_500_when_the_update_lost_a_race(client, monkeypatch):
    monkeypatch.setattr(store, "get_pool", lambda: OrphanPool())

    assert client.post("/record/lines/record:5/fine").status_code == 404


class MemoryFines:
    """store.mark_fine over a dict of the lines that exist, with the update's once-only rule."""

    def __init__(self) -> None:
        self.lines: dict[tuple[str, int | uuid.UUID], dict] = {}
        self.calls: list[tuple[str, int | uuid.UUID]] = []

    def seed(self, kind: str, key: int | uuid.UUID, *, held: bool = False) -> None:
        self.lines[(kind, key)] = {"held": held, "verdict_at": None}

    async def mark_fine(self, kind, key):
        self.calls.append((kind, key))
        line = self.lines.get((kind, key))
        if line is None:
            return "missing", None
        if line["held"]:
            return "held", None
        if line["verdict_at"] is not None:
            return "already", line["verdict_at"]
        line["verdict_at"] = NOON
        return "marked", NOON


@pytest.fixture
def fines(monkeypatch) -> MemoryFines:
    memory = MemoryFines()
    monkeypatch.setattr(store, "mark_fine", memory.mark_fine)
    return memory


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings, "api_key", "")
    monkeypatch.setattr(settings, "spend_alert_timezone", "America/New_York")
    api = FastAPI()
    api.include_router(
        record_router.router, prefix="/record", dependencies=[Depends(verify_api_key)]
    )
    return TestClient(api)


@pytest.fixture
def reads(monkeypatch) -> dict:
    """The rows the digest read returns, and the windows it was asked for."""
    seen: dict = {"records": [_row(812)], "runs": [], "windows": []}

    async def records(start, end):
        seen["windows"].append((start, end))
        return seen["records"]

    async def runs(start, end):
        return seen["runs"]

    monkeypatch.setattr(store, "digest_records", records)
    monkeypatch.setattr(store, "digest_runs", runs)
    return seen


def test_get_digest_answers_lines_and_window(client, reads):
    reads["records"] = [_row(812, at=NOON - timedelta(hours=1))]
    reads["runs"] = [_run()]

    resp = client.get("/record/digest")

    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"timezone", "start", "end", "lines", "unreviewed", "omitted"}
    assert body["timezone"] == "America/New_York"
    assert [line["id"] for line in body["lines"]] == [f"run:{RUN_ID}", "record:812"]
    assert all(set(line) == LINE_KEYS for line in body["lines"])
    assert (body["unreviewed"], body["omitted"]) == (2, 0)


@pytest.mark.parametrize("days", [0, 8, -1])
def test_a_days_outside_one_to_seven_is_a_422(client, reads, days):
    assert client.get("/record/digest", params={"days": days}).status_code == 422
    assert reads["windows"] == []


@pytest.mark.parametrize(("days", "hours"), [(None, 24), (1, 24), (2, 48), (7, 168)])
def test_the_window_reaches_back_whole_local_days_to_the_end_of_today(client, reads, days, hours):
    resp = client.get("/record/digest", params={} if days is None else {"days": days})

    assert resp.status_code == 200
    [(start, end)] = reads["windows"]
    assert start <= datetime.now(UTC) < end
    assert timedelta(hours=hours - 1) <= end - start <= timedelta(hours=hours + 1)


def test_marking_fine_records_once(client, fines):
    fines.seed("record", 812)

    first = client.post("/record/lines/record:812/fine")
    again = client.post("/record/lines/record:812/fine")

    assert (first.status_code, again.status_code) == (200, 200)
    assert first.json()["id"] == "record:812"
    assert first.json()["verdict"] == "fine"
    assert (first.json()["changed"], again.json()["changed"]) == (True, False)
    assert again.json()["verdict_at"] == first.json()["verdict_at"]
    assert datetime.fromisoformat(first.json()["verdict_at"].replace("Z", "+00:00")) == NOON
    assert fines.calls == [("record", 812), ("record", 812)]


def test_marking_a_run_line_fine_asks_for_the_run(client, fines):
    fines.seed("run", RUN_ID)

    resp = client.post(f"/record/lines/run:{RUN_ID}/fine")

    assert (resp.status_code, resp.json()["changed"]) == (200, True)
    assert resp.json()["id"] == f"run:{RUN_ID}"
    assert fines.calls == [("run", RUN_ID)]


@pytest.mark.parametrize("line_id", ["record:999", f"run:{uuid.uuid4()}"])
def test_marking_a_chat_row_or_a_read_is_a_404(client, fines, line_id):
    assert client.post(f"/record/lines/{line_id}/fine").status_code == 404


def test_marking_a_waiting_ask_is_a_409(client, fines):
    fines.seed("record", 10, held=True)

    resp = client.post("/record/lines/record:10/fine")

    assert resp.status_code == 409
    assert fines.lines[("record", 10)]["verdict_at"] is None


@pytest.mark.parametrize("line_id", ["foo:1", "record:x", "record:", "run:not-a-uuid", "812"])
def test_a_line_id_of_another_shape_is_a_422(client, fines, line_id):
    resp = client.post(f"/record/lines/{line_id}/fine")

    assert resp.status_code == 422
    assert fines.calls == []


@pytest.mark.parametrize("line_id", ["record:1%0A", f"run:{RUN_ID}%0A"])
def test_a_line_id_with_a_trailing_newline_is_a_422(client, fines, line_id):
    fines.seed("record", 1)
    fines.seed("run", RUN_ID)

    resp = client.post(f"/record/lines/{line_id}/fine")

    assert resp.status_code == 422
    assert fines.calls == []


def test_the_app_mounts_the_record_routes_behind_the_api_key(monkeypatch):
    from app.main import app

    monkeypatch.setattr(settings, "api_key", "secret")
    paths = app.openapi()["paths"]

    assert "get" in paths["/record/digest"]
    assert "post" in paths["/record/lines/{line_id}/fine"]
    client = TestClient(app)
    assert client.get("/record/digest").status_code == 401
    assert client.post("/record/lines/record:1/fine").status_code == 401


def test_a_done_filing_with_an_undo_is_undoable_and_one_without_is_not(digest):
    result = _build(digest, [_row(1, undo=True), _row(2, undo=False, at=NOON - timedelta(hours=1))])

    assert [(line.id, line.undoable) for line in result.lines] == [
        ("record:1", True),
        ("record:2", False),
    ]


def test_a_filing_undone_by_a_done_unfile_is_an_undone_line_and_not_unreviewed(digest):
    result = _build(
        digest,
        [_row(1, undo=True, undo_of=True), _row(2, at=NOON - timedelta(hours=1))],
    )

    undone, other = result.lines
    assert (undone.outcome, undone.undoable, undone.kind) == ("undone", False, "did")
    assert (other.outcome, other.verdict) == ("done", None)
    assert result.unreviewed == 1
    assert "undone" in typing.get_args(digest_module.Outcome)


def test_undoing_leaves_the_verdict_column_to_fine_only(digest):
    result = _build(digest, [_row(1, undo=True, undo_of=True, verdict="fine")])

    [line] = result.lines
    assert (line.outcome, line.verdict, result.unreviewed) == ("undone", "fine", 0)


def test_an_approved_filing_is_undoable_through_its_release_row(digest):
    held = _row(1, status="released", approval_id="a-1", effect=None, target=None)
    release = _row(2, approval_id="a-1", undo=True, at=NOON + timedelta(minutes=1))

    [line] = _build(digest, [held, release]).lines

    assert (line.id, line.kind, line.outcome, line.undoable) == (
        "record:1",
        "asked",
        "approved",
        True,
    )


def test_an_approved_filing_undone_through_its_release_row_is_an_undone_line(digest):
    held = _row(1, status="released", approval_id="a-1", effect=None, target=None)
    release = _row(2, approval_id="a-1", undo=True, undo_of=True, at=NOON + timedelta(minutes=1))

    result = _build(digest, [held, release])

    [line] = result.lines
    assert (line.id, line.outcome, line.undoable) == ("record:1", "undone", False)
    assert result.unreviewed == 0


def test_the_undo_route_is_mounted_behind_the_api_key(monkeypatch):
    from app.main import app

    monkeypatch.setattr(settings, "api_key", "secret")
    paths = app.openapi()["paths"]

    assert "post" in paths["/record/lines/{line_id}/undo"]
    assert TestClient(app).post("/record/lines/record:1/undo").status_code == 401


@pytest.mark.parametrize("line_id", ["foo:1", "record:x", "record:", "run:not-a-uuid", "812"])
def test_an_undo_of_a_line_id_of_another_shape_is_a_422(client, line_id):
    assert client.post(f"/record/lines/{line_id}/undo").status_code == 422


@pytest.mark.parametrize("line_id", ["record:1%0A", f"run:{RUN_ID}%0A"])
def test_an_undo_of_a_line_id_with_a_trailing_newline_is_a_422(client, line_id):
    assert client.post(f"/record/lines/{line_id}/undo").status_code == 422
