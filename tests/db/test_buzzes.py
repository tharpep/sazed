"""Buzzes on Postgres: storage, the routes, what clears them, the 07:00 and 09:00 sends."""

import asyncio
import json
import logging
import uuid
from datetime import datetime, timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import asyncpg
import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from app import http_client
from app.automations import runner
from app.config import settings
from app.intake import service as intake
from app.intake.policy import GithubEvent
from app.migrations import run_migrations

NY = ZoneInfo("America/New_York")
NOON = datetime(2026, 12, 29, 12, 0, tzinfo=NY)
NIGHT = datetime(2026, 12, 29, 3, 1, tzinfo=NY)
SEVEN = datetime(2026, 12, 29, 7, 0, tzinfo=NY)
NINE = datetime(2026, 12, 29, 9, 0, tzinfo=NY)
SECOND = timedelta(seconds=1)
MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)

MUTED = "Muted itself. You left the last 3 alone"
FAILED = "A job or automation failed"
BUZZ_FIELDS = {
    "id",
    "at",
    "title",
    "why",
    "kind",
    "times",
    "state",
    "open",
    "corrected",
    "can_correct",
    "url",
    "message",
}
AUTO = uuid.UUID(int=9)


class Clock:
    def __init__(self) -> None:
        self.at = NOON

    def __call__(self) -> datetime:
        return self.at


@pytest.fixture
async def db(pool):
    await pool.execute("DELETE FROM buzzes")
    await pool.execute("DELETE FROM buzz_kinds")
    return pool


@pytest.fixture
def clock(monkeypatch) -> Clock:
    from app.buzzes import service

    clock = Clock()
    monkeypatch.setattr(service, "now", clock)
    return clock


@pytest.fixture
def morning():
    from app.buzzes import morning

    return morning


@pytest_asyncio.fixture
async def api(db, clock):
    from app.routers import buzzes as buzzes_router

    app = FastAPI()
    app.include_router(buzzes_router.router, prefix="/buzzes")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


class Gateway:
    """The gateway as Sazed sees it. A /notify without a buzz_id asks Sazed first, as the real
    one does; `phone` holds what reached the phone."""

    def __init__(self, sazed: httpx.AsyncClient) -> None:
        self.sazed = sazed
        self.asked: list[dict] = []
        self.phone: list[dict] = []
        self.answer: int | Exception = 200
        self.bills: list[dict] = []
        self.lists: dict[str, list[dict]] = {}

    @staticmethod
    def _answer(method: str, url: str, status: int, body) -> httpx.Response:
        return httpx.Response(status, json=body, request=httpx.Request(method, url))

    async def post(self, url, json=None, **kwargs):
        assert urlsplit(url).path == "/notify", url
        self.asked.append(json)
        if isinstance(self.answer, Exception):
            raise self.answer
        if self.answer != 200:
            return self._answer("POST", url, self.answer, {})
        if not json.get("buzz_id"):
            refs = dict(json.get("refs") or {})
            notice = {
                "kind": json.get("kind") or "asked",
                "subjects": json.get("subjects") or [],
                "level": json.get("level"),
                "title": json["title"],
                "message": json["message"],
                "refs": refs,
                "url": json.get("url") or refs.get("url"),
            }
            decided = (await self.sazed.post("/buzzes/decide", json=notice)).json()
            if decided["state"] != "buzzed":
                return self._answer("POST", url, 200, {"state": decided["state"]})
        self.phone.append(json)
        return self._answer("POST", url, 200, {"status": 1, "request": "r"})

    async def get(self, url, **kwargs):
        path = urlsplit(url).path
        if path == "/finance/upcoming":
            return self._answer("GET", url, 200, self.bills)
        if path == "/tasks/lists":
            lists = [{"id": key, "title": key} for key in self.lists]
            return self._answer("GET", url, 200, {"lists": lists, "count": len(lists)})
        parts = path.strip("/").split("/")
        assert parts[:2] == ["tasks", "lists"] and parts[3:] == ["tasks"], url
        tasks = self.lists[parts[2]]
        return self._answer("GET", url, 200, {"tasks": tasks, "count": len(tasks)})

    async def request(self, method, url, **kwargs):
        return await (self.get if method == "GET" else self.post)(url, **kwargs)


@pytest.fixture
def gateway(api, monkeypatch) -> Gateway:
    fake = Gateway(api)
    monkeypatch.setattr(http_client, "_client", fake)
    monkeypatch.setattr(settings, "gateway_url", "http://gateway.test")
    return fake


async def _decide(
    api,
    clock,
    kind="run_failed",
    subjects=("automation:1",),
    *,
    title="Brief failed",
    message="boom",
    level=None,
    refs=None,
    url=None,
) -> dict:
    """Ask about one notice at the clock's time, then move the clock on a second."""
    body = {
        "kind": kind,
        "subjects": list(subjects),
        "level": level,
        "title": title,
        "message": message,
        "refs": refs or {},
        "url": url,
    }
    resp = await api.post("/buzzes/decide", json=body)
    assert resp.status_code == 200, resp.text
    clock.at += SECOND
    return resp.json()


async def _states(api, clock, n: int, **kwargs) -> list[str]:
    return [(await _decide(api, clock, **kwargs))["state"] for _ in range(n)]


async def _rows(db) -> list[dict]:
    return [dict(r) for r in await db.fetch("SELECT * FROM buzzes ORDER BY at, id")]


async def _row(db, buzz_id: str) -> dict:
    [row] = [r for r in await _rows(db) if str(r["id"]) == buzz_id]
    return row


async def _week(api) -> dict:
    resp = await api.get("/buzzes")
    assert resp.status_code == 200
    return resp.json()


async def _listed(api, buzz_id: str) -> dict:
    week = await _week(api)
    [buzz] = [b for k in ("waiting", "buzzed", "held") for b in week[k] if b["id"] == buzz_id]
    return buzz


async def _kind(api, kind_id: str) -> dict:
    [kind] = [k for k in (await _week(api))["kinds"] if k["id"] == kind_id]
    return kind


async def _settings(api, kind_id: str) -> tuple:
    k = await _kind(api, kind_id)
    return (k["on"], k["repeats"], k["at_night"], k["muted_at"])


async def _change(api, kind_id: str, **change) -> dict:
    resp = await api.patch(f"/buzzes/kinds/{kind_id}", json=change)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _clear(api, subject: str, *kinds: str) -> int:
    body = {"kinds": list(kinds or ["run_failed"]), "subject": subject}
    resp = await api.post("/buzzes/clear", json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()["cleared"]


async def _correct(api, buzz_id: str) -> httpx.Response:
    return await api.post(f"/buzzes/{buzz_id}/correct")


async def _undo(api, buzz_id: str) -> httpx.Response:
    return await api.delete(f"/buzzes/{buzz_id}/correct")


async def _go(api, buzz_id: str) -> httpx.Response:
    return await api.get(f"/buzzes/{buzz_id}/go")


async def _at_seven(clock, morning, at: datetime = SEVEN) -> None:
    clock.at = at
    await morning.send_waiting(at)


async def test_the_tables_have_the_agreed_columns(db):
    found = await db.fetch(
        "SELECT table_name, column_name FROM information_schema.columns"
        " WHERE table_name IN ('buzzes', 'buzz_kinds')"
    )
    columns: dict[str, set[str]] = {}
    for row in found:
        columns.setdefault(row["table_name"], set()).add(row["column_name"])
    assert columns["buzz_kinds"] >= {"kind", "on", "repeats", "at_night", "muted_at", "changed_at"}
    assert columns["buzzes"] >= {
        "id",
        "at",
        "last_at",
        "kind",
        "subjects",
        "open_subjects",
        "level",
        "title",
        "message",
        "refs",
        "url",
        "state",
        "why",
        "times",
        "buzzed_at",
        "opened_at",
        "seen_at",
        "cleared_at",
        "correction",
    }


async def test_the_migration_applies_twice_and_keeps_the_rows(api, db, clock, database_dsn):
    await _decide(api, clock)
    await _change(api, "question", on=False)
    before = await _rows(db)

    await db.execute("DELETE FROM schema_migrations WHERE version = 60")
    try:
        await run_migrations(database_dsn)
    except asyncpg.PostgresError as exc:
        raise AssertionError("migration 060 is not safe to run twice") from exc

    assert await db.fetchval("SELECT count(*) FROM schema_migrations WHERE version = 60") == 1
    assert await _rows(db) == before
    assert await db.fetchval("SELECT count(*) FROM buzz_kinds") == 1


async def test_the_kinds_table_holds_only_changes(api, db, clock):
    await _decide(api, clock)
    await _week(api)
    assert await db.fetchval("SELECT count(*) FROM buzz_kinds") == 0


async def test_a_first_failure_is_answered_and_stored(api, db, clock):
    answer = await _decide(
        api,
        clock,
        level=3,
        refs={"automation": "1"},
        url="https://example.com/run/1",
    )
    assert set(answer) == {"id", "state", "warn"}
    assert (answer["state"], answer["warn"]) == ("buzzed", False)

    [row] = await _rows(db)
    assert str(row["id"]) == answer["id"]
    assert (row["kind"], row["state"], row["why"]) == ("run_failed", "buzzed", "Something broke")
    assert (row["title"], row["message"], row["level"]) == ("Brief failed", "boom", 3)
    assert (row["subjects"], row["open_subjects"]) == (["automation:1"], ["automation:1"])
    assert json.loads(row["refs"]) == {"automation": "1"}
    assert row["url"] == "https://example.com/run/1"
    assert row["times"] == 1
    assert row["at"] == row["last_at"] == row["buzzed_at"] == NOON
    assert [row[k] for k in ("opened_at", "seen_at", "cleared_at", "correction")] == [None] * 4


async def test_repeats_fold_into_one_held_row(api, db, clock):
    await _decide(api, clock)
    clock.at = NOON + HOUR
    await _decide(api, clock, title="Brief failed again")
    clock.at = NOON + 2 * HOUR
    answer = await _decide(
        api,
        clock,
        title="Brief failed a third time",
        message="timed out",
        refs={"automation": "1"},
        url="https://example.com/run/3",
    )

    assert answer["state"] == "held"
    first, held = await _rows(db)
    assert (first["state"], first["times"]) == ("buzzed", 1)
    assert (held["state"], held["why"], held["times"]) == (
        "held",
        "Still failing since Tuesday",
        2,
    )
    assert (held["title"], held["message"]) == ("Brief failed a third time", "timed out")
    assert json.loads(held["refs"]) == {"automation": "1"}
    assert held["url"] == "https://example.com/run/3"
    assert (held["at"], held["last_at"]) == (NOON + HOUR, NOON + 2 * HOUR)
    [listed] = (await _week(api))["held"]
    assert datetime.fromisoformat(listed["at"]) == NOON + 2 * HOUR
    assert listed["times"] == 2


@pytest.mark.parametrize(
    ("later", "held_rows"),
    [(7 * DAY - MINUTE, 1), (7 * DAY + MINUTE, 2)],
    ids=["under 7 days", "over 7 days"],
)
async def test_a_held_row_takes_repeats_for_7_days(api, db, clock, later, held_rows):
    await _decide(api, clock)
    clock.at = NOON + HOUR
    await _decide(api, clock)
    clock.at = NOON + HOUR + later
    await _decide(api, clock)

    assert [r["state"] for r in await _rows(db)].count("held") == held_rows


async def test_held_rows_fold_only_with_the_same_subjects(api, db, clock):
    for subject in ("automation:1", "automation:2"):
        assert await _states(api, clock, 2, subjects=[subject]) == ["buzzed", "held"]
    held = [r for r in await _rows(db) if r["state"] == "held"]
    assert [(r["subjects"], r["times"]) for r in held] == [
        (["automation:1"], 1),
        (["automation:2"], 1),
    ]


async def test_held_rows_about_nothing_named_never_fold(api, db, clock):
    for title in ("Morning brief", "Daily scout"):
        await _decide(api, clock, "routine", [], title=title)
    assert [(r["title"], r["times"]) for r in await _rows(db)] == [
        ("Morning brief", 1),
        ("Daily scout", 1),
    ]


async def test_held_rows_fold_only_with_the_same_reason(api, db, clock):
    await _states(api, clock, 2)
    await _change(api, "run_failed", on=False)
    await _decide(api, clock)

    held = [r for r in await _rows(db) if r["state"] == "held"]
    assert [r["why"] for r in held] == ["Still failing since Tuesday", "You turned this off"]


@pytest.mark.parametrize(
    ("kind", "subjects", "state"),
    [
        ("run_failed", ["job:2"], "held"),
        ("run_failed", ["job:2", "job:9"], "held"),
        ("run_failed", ["job:9"], "buzzed"),
        ("deploy_failed", ["job:2"], "buzzed"),
    ],
    ids=["one of them", "one shared", "none shared", "another kind"],
)
async def test_a_repeat_is_the_same_kind_sharing_a_subject(api, clock, kind, subjects, state):
    await _decide(api, clock, subjects=["job:1", "job:2"])
    assert (await _decide(api, clock, kind, subjects))["state"] == state


async def test_a_notice_with_no_subjects_repeats_nothing(api, clock):
    assert await _states(api, clock, 2, subjects=[]) == ["buzzed", "buzzed"]


async def test_a_held_one_is_not_what_a_repeat_is_compared_with(api, clock):
    await _change(api, "run_failed", on=False)
    await _decide(api, clock)
    await _change(api, "run_failed", on=True)
    assert (await _decide(api, clock))["state"] == "buzzed"


async def test_one_still_waiting_is_what_a_repeat_is_compared_with(api, db, clock):
    clock.at = NIGHT
    assert await _states(api, clock, 2) == ["waiting", "held"]
    assert [r["why"] for r in await _rows(db)] == [
        "Came in while quiet",
        "Still failing since Tuesday",
    ]


async def test_still_failing_names_the_owners_day_not_the_utc_one(api, db, clock):
    clock.at = datetime(2026, 12, 28, 22, 0, tzinfo=NY)
    await _decide(api, clock)
    clock.at = NOON
    await _decide(api, clock)
    assert (await _rows(db))[-1]["why"] == "Still failing since Monday"


async def test_storage_buzzes_again_only_at_a_higher_level(api, clock):
    got = [
        (await _decide(api, clock, "storage_warning", ["storage:tank"], level=level))["state"]
        for level in (85, 85, 80, 90, 85, 95)
    ]
    assert got == ["buzzed", "held", "held", "buzzed", "held", "buzzed"]


async def test_a_daily_kind_buzzes_once_a_day(api, db, clock):
    await _change(api, "run_failed", repeats="daily")
    states = []
    for later in (timedelta(), 10 * HOUR, 24 * HOUR):
        clock.at = NOON + later
        states.append((await _decide(api, clock))["state"])
    assert states == ["buzzed", "held", "buzzed"]
    assert (await _rows(db))[1]["why"] == "It buzzed in the last day"


async def test_the_same_failure_asked_at_once_buzzes_once(api, db, clock):
    answers = await asyncio.gather(*(_decide(api, clock) for _ in range(4)))
    assert sorted(a["state"] for a in answers) == ["buzzed", "held", "held", "held"]
    rows = await _rows(db)
    assert sorted((r["state"], r["times"]) for r in rows) == [("buzzed", 1), ("held", 3)]


async def test_an_unknown_kind_is_taken_as_asked_and_logged(api, clock, caplog):
    caplog.set_level(logging.INFO)
    answer = await _decide(api, clock, "nonsense_kind")
    assert answer["state"] == "buzzed"
    assert (await _listed(api, answer["id"]))["kind"] == "asked"
    assert "nonsense_kind" in caplog.text


@pytest.mark.parametrize("url", ["javascript:alert(1)", "ftp://example.com/a", "/relative", ""])
async def test_only_web_addresses_are_stored(api, db, clock, url):
    answer = await _decide(api, clock, url=url)
    assert answer["state"] == "buzzed"
    assert (await _row(db, answer["id"]))["url"] is None
    assert (await _go(api, answer["id"])).status_code == 404


async def test_rows_older_than_30_days_are_deleted(api, db, clock, gateway, morning):
    for days in (31, 29):
        clock.at = NOON - days * DAY
        await _decide(api, clock, "question", [f"job:{days}"], title=f"{days} days old")
    clock.at = NOON
    await _decide(api, clock, "question", ["job:0"], title="new")
    await morning.send_waiting(NOON)
    await morning.send_dates(NOON)

    assert [r["title"] for r in await _rows(db)] == ["29 days old", "new"]


@pytest.mark.parametrize("url", ["https://example.com/pr/1", "http://example.com/pr/1"])
async def test_go_redirects_and_marks_it_opened_once(api, db, clock, url):
    buzz_id = (await _decide(api, clock, url=url))["id"]
    clock.at = NOON + MINUTE
    first = await _go(api, buzz_id)
    clock.at = NOON + HOUR
    again = await _go(api, buzz_id)

    assert [(r.status_code, r.headers["location"]) for r in (first, again)] == [(302, url)] * 2
    assert (await _row(db, buzz_id))["opened_at"] == NOON + MINUTE


async def _unsent(api, buzz_id: str) -> bool:
    resp = await api.post(f"/buzzes/{buzz_id}/unsent")
    assert resp.status_code == 200, resp.text
    return resp.json()["waiting"]


async def test_a_buzz_that_was_not_sent_waits_and_goes_out_a_minute_later(
    api, db, clock, gateway, morning
):
    buzz_id = (await _decide(api, clock))["id"]

    assert await _unsent(api, buzz_id) is True

    listed = await _listed(api, buzz_id)
    assert (listed["state"], listed["why"]) == (
        "waiting",
        "Your phone couldn't be reached. Trying again",
    )
    await _at_seven(clock, morning, NOON + MINUTE)
    assert [p["buzz_id"] for p in gateway.phone] == [buzz_id]
    row = await _row(db, buzz_id)
    assert (row["state"], row["buzzed_at"]) == ("buzzed", NOON + MINUTE)


@pytest.mark.parametrize(("at_night", "sent"), [(True, 1), (False, 0)])
async def test_an_unsent_buzz_goes_out_at_night_only_when_its_kind_may(
    api, db, clock, gateway, morning, at_night, sent
):
    await _change(api, "app_down", at_night=True)
    clock.at = NIGHT
    buzz_id = (await _decide(api, clock, "app_down", ["service:a"]))["id"]
    await _unsent(api, buzz_id)
    await _change(api, "app_down", at_night=at_night)

    await _at_seven(clock, morning, NIGHT + MINUTE)

    assert len(gateway.phone) == sent


async def test_an_unsent_buzz_about_something_fixed_is_not_sent_again(api, clock, gateway, morning):
    buzz_id = (await _decide(api, clock))["id"]
    await _clear(api, "automation:1")

    assert await _unsent(api, buzz_id) is False

    await _at_seven(clock, morning, NOON + MINUTE)
    assert gateway.phone == []
    listed = await _listed(api, buzz_id)
    assert (listed["state"], listed["can_correct"]) == ("held", False)


async def test_what_already_waits_stays_waiting_when_unsent(api, db, clock):
    clock.at = NIGHT
    buzz_id = (await _decide(api, clock))["id"]
    before = await _rows(db)
    assert await _unsent(api, buzz_id) is True
    assert await _rows(db) == before


@pytest.mark.parametrize("what", ["held", "opened"])
async def test_what_will_not_be_sent_again_says_so(api, db, clock, what):
    answer = await _decide(api, clock, url="https://example.com/1")
    if what == "held":
        answer = await _decide(api, clock)
    if what == "opened":
        await _go(api, answer["id"])
    before = await _rows(db)

    assert await _unsent(api, answer["id"]) is False
    assert await _rows(db) == before


async def test_opening_a_row_on_the_page_counts_as_opening_it(api, db, clock):
    buzz_id = (await _decide(api, clock))["id"]
    clock.at = NOON + MINUTE

    assert (await api.post(f"/buzzes/{buzz_id}/opened")).status_code == 204

    assert (await _row(db, buzz_id))["opened_at"] == NOON + MINUTE
    unknown = await api.post(f"/buzzes/{uuid.UUID(int=404)}/opened")
    assert unknown.status_code == 404


async def test_go_without_an_address_is_404(api, clock):
    buzz_id = (await _decide(api, clock))["id"]
    assert (await _go(api, buzz_id)).status_code == 404


async def test_a_listed_buzz_has_the_consoles_fields(api, clock):
    answer = await _decide(api, clock)
    [buzz] = (await _week(api))["buzzed"]
    assert set(buzz) == BUZZ_FIELDS
    assert datetime.fromisoformat(buzz.pop("at")) == NOON
    assert buzz == {
        "id": answer["id"],
        "title": "Brief failed",
        "why": "Something broke",
        "kind": "run_failed",
        "times": 1,
        "state": "buzzed",
        "open": None,
        "corrected": None,
        "can_correct": True,
        "url": None,
        "message": "boom",
    }


async def test_a_listed_buzz_with_an_address_opens_through_its_button(api, clock):
    buzz_id = (await _decide(api, clock, url="https://example.com/1"))["id"]
    assert (await _listed(api, buzz_id))["url"] == f"/api/buzzes/{buzz_id}/go"


async def test_a_new_row_takes_the_gateways_id_and_a_folded_one_keeps_its_own(api, db, clock):
    ids = [str(uuid.uuid4()) for _ in range(3)]
    body = {"kind": "run_failed", "subjects": ["job:1"], "title": "T", "message": "M"}
    answers = []
    for buzz_id in ids:
        answers.append((await api.post("/buzzes/decide", json=body | {"id": buzz_id})).json()["id"])
        clock.at += SECOND

    assert answers == [ids[0], ids[1], ids[1]]
    assert [str(r["id"]) for r in await _rows(db)] == ids[:2]


@pytest.mark.parametrize(
    ("refs", "opens"),
    [
        ({"card": "c1"}, "backlog:c1"),
        ({"job": "j1"}, "job:j1"),
        ({"automation": "a1"}, "automation:a1"),
        ({"dispatch": "d1"}, "dispatch:d1"),
        ({"service": "s1"}, "service:s1"),
        ({"url": "https://example.com"}, None),
        ({}, None),
    ],
    ids=str,
)
async def test_a_listed_buzz_names_the_screen_it_opens(api, clock, refs, opens):
    buzz_id = (await _decide(api, clock, refs=refs))["id"]
    assert (await _listed(api, buzz_id))["open"] == opens


async def test_each_state_has_its_list_newest_first(api, clock):
    ids = {}
    for name, at in (("old", NIGHT), ("new", NIGHT + MINUTE)):
        clock.at = at
        ids[f"waiting {name}"] = (await _decide(api, clock, "app_down", [f"service:{name}"]))["id"]
    for name, at in (("old", NOON), ("new", NOON + MINUTE)):
        clock.at = at
        ids[f"buzzed {name}"] = (await _decide(api, clock, "question", [f"job:{name}"]))["id"]

    week = await _week(api)
    assert [b["id"] for b in week["waiting"]] == [ids["waiting new"], ids["waiting old"]]
    assert [b["id"] for b in week["buzzed"]] == [ids["buzzed new"], ids["buzzed old"]]
    assert week["held"] == []


async def test_held_lists_what_broke_first_then_newest(api, clock):
    await _decide(api, clock, "run_failed", ["job:1"])
    await _decide(api, clock, "storage_warning", ["storage:tank"])
    for kind, subject in (
        ("job_done", "job:2"),
        ("run_failed", "job:1"),
        ("session_quiet", "session:1"),
        ("storage_warning", "storage:tank"),
    ):
        clock.at += MINUTE
        assert (await _decide(api, clock, kind, [subject]))["state"] == "held"
    assert [b["kind"] for b in (await _week(api))["held"]] == [
        "storage_warning",
        "run_failed",
        "session_quiet",
        "job_done",
    ]


async def test_only_the_last_7_days_are_listed(api, clock):
    for days, title in ((8, "eight days"), (6, "six days")):
        clock.at = NOON - days * DAY
        await _decide(api, clock, "question", [f"job:{days}"], title=title)
    clock.at = NOON
    assert [b["title"] for b in (await _week(api))["buzzed"]] == ["six days"]


async def test_clearing_a_failure_lets_the_next_one_buzz(api, db, clock):
    buzz_id = (await _decide(api, clock))["id"]
    clock.at = NOON + HOUR
    assert await _clear(api, "automation:1") == 1

    row = await _row(db, buzz_id)
    assert (row["state"], row["cleared_at"]) == ("buzzed", NOON + HOUR)
    assert (row["subjects"], row["open_subjects"]) == (["automation:1"], [])
    assert (await _decide(api, clock))["state"] == "buzzed"


async def test_an_incident_clears_when_its_last_subject_does(api, db, clock):
    buzz_id = (await _decide(api, clock, subjects=["job:1", "job:2"]))["id"]

    assert await _clear(api, "job:1") == 0
    row = await _row(db, buzz_id)
    assert (row["open_subjects"], row["cleared_at"]) == (["job:2"], None)
    assert (await _decide(api, clock, subjects=["job:2"]))["state"] == "held"

    await _clear(api, "job:2")
    row = await _row(db, buzz_id)
    assert (row["open_subjects"], row["cleared_at"] is None) == ([], False)


async def test_clearing_touches_only_the_named_kinds_and_subject(api, db, clock):
    await _decide(api, clock, "run_failed", ["pr:o/r#1"])
    await _decide(api, clock, "merge_call", ["pr:o/r#1"])
    await _decide(api, clock, "deploy_failed", ["pr:o/r#1"])
    await _decide(api, clock, "run_failed", ["pr:o/r#2"])

    assert await _clear(api, "pr:o/r#1", "run_failed", "merge_call") == 2
    assert [r["cleared_at"] is None for r in await _rows(db)] == [False, False, True, True]


async def test_clearing_what_is_not_there_clears_nothing(api, clock):
    await _decide(api, clock)
    assert await _clear(api, "automation:2") == 0


async def test_a_cleared_held_row_takes_no_more_repeats(api, db, clock):
    await _states(api, clock, 2)
    await _clear(api, "automation:1")
    assert await _states(api, clock, 2) == ["buzzed", "held"]
    assert [r["times"] for r in await _rows(db) if r["state"] == "held"] == [1, 1]


async def test_a_waiting_one_that_clears_is_held_and_never_sent(api, db, clock, gateway, morning):
    clock.at = NIGHT
    buzz_id = (await _decide(api, clock))["id"]
    assert await _clear(api, "automation:1") == 1

    row = await _row(db, buzz_id)
    assert (row["state"], row["why"]) == ("held", "Fixed itself before it buzzed")
    assert (await _listed(api, buzz_id))["can_correct"] is False
    assert (await _correct(api, buzz_id)).status_code == 409
    await _at_seven(clock, morning)
    assert gateway.asked == []


@pytest.mark.parametrize("status", ["success", "skipped"])
async def test_an_automation_run_that_works_clears_its_failure(api, db, clock, monkeypatch, status):
    async def call(action):
        return status, "All quiet."

    monkeypatch.setattr(runner, "_run_gateway_call", call)
    mine = (await _decide(api, clock, subjects=[f"automation:{AUTO}"]))["id"]
    other = (await _decide(api, clock, subjects=["automation:other"]))["id"]

    await runner._execute(_automation(), uuid.uuid4())

    assert (await _row(db, mine))["cleared_at"] is not None
    assert (await _row(db, other))["cleared_at"] is None


async def test_a_failed_automation_run_repeats_quietly(api, db, clock, gateway, monkeypatch):
    async def call(action):
        raise RuntimeError("gateway down")

    monkeypatch.setattr(runner, "_run_gateway_call", call)
    monkeypatch.setattr(settings, "automation_alerts", True)

    for _ in range(3):
        await runner._execute(_automation(), uuid.uuid4())
        clock.at += HOUR

    assert len(gateway.phone) == 1
    assert [(r["state"], r["times"], r["cleared_at"]) for r in await _rows(db)] == [
        ("buzzed", 1, None),
        ("held", 2, None),
    ]


def _automation() -> dict:
    return {
        "id": AUTO,
        "name": "Morning brief",
        "outputs": {},
        "action": {"type": "gateway_call", "method": "GET", "path": "/x"},
    }


def _closed_pr(number: int, *, merged: bool) -> GithubEvent:
    return GithubEvent(
        event="pull_request",
        action="closed",
        repo="Tharpep/Sazed",
        number=number,
        is_pr=True,
        sender="tharpep",
        merged=merged,
    )


@pytest.mark.parametrize("merged", [True, False], ids=["merged", "closed unmerged"])
async def test_a_merged_pull_request_clears_its_buzzes(api, db, clock, merged):
    subject = "pr:tharpep/sazed#7"
    await _decide(api, clock, "merge_call", [subject])
    await _decide(api, clock, "run_failed", [subject])
    await _decide(api, clock, "merge_call", ["pr:tharpep/sazed#8"])

    await intake.route_github(_closed_pr(7, merged=merged))

    assert [r["cleared_at"] is not None for r in await _rows(db)] == [merged, merged, False]


async def test_a_waiting_one_can_be_told_not_to_buzz(api, db, clock, gateway, morning):
    clock.at = NIGHT
    mine = (await _decide(api, clock))["id"]
    other = (await _decide(api, clock, "app_down", ["service:a"], title="App down"))["id"]

    resp = await _correct(api, mine)

    assert resp.status_code == 200
    assert resp.json() == await _week(api)
    buzz = await _listed(api, mine)
    assert (buzz["state"], buzz["corrected"]) == ("waiting", "This one won't buzz at 07:00.")
    assert (await _listed(api, other))["corrected"] is None
    assert (await _row(db, mine))["seen_at"] is not None
    assert await db.fetchval("SELECT count(*) FROM buzz_kinds") == 0

    await _at_seven(clock, morning)

    [sent] = gateway.phone
    assert (sent["buzz_id"], sent["title"]) == (other, "App down")
    row = await _row(db, mine)
    assert (row["state"], row["why"], row["buzzed_at"]) == (
        "held",
        "You saw it before it buzzed",
        None,
    )
    assert (await _listed(api, mine))["can_correct"] is False
    assert (await _correct(api, mine)).status_code == 409


async def test_undoing_a_waiting_correction_sends_it_after_all(api, db, clock, gateway, morning):
    clock.at = NIGHT
    buzz_id = (await _decide(api, clock))["id"]
    await _correct(api, buzz_id)

    resp = await _undo(api, buzz_id)

    assert resp.status_code == 200
    assert resp.json() == await _week(api)
    assert (await _listed(api, buzz_id))["corrected"] is None
    assert (await _row(db, buzz_id))["seen_at"] is None
    await _at_seven(clock, morning)
    assert [p["buzz_id"] for p in gateway.phone] == [buzz_id]


async def test_correcting_a_buzz_holds_its_kind_back(api, clock):
    first = (await _decide(api, clock, subjects=["job:1"]))["id"]
    second = (await _decide(api, clock, subjects=["job:2"]))["id"]
    held = (await _decide(api, clock, subjects=["job:2"]))["id"]
    other = (await _decide(api, clock, "question", ["job:3"]))["id"]

    resp = await _correct(api, first)

    assert resp.status_code == 200
    assert resp.json() == await _week(api)
    assert (await _kind(api, "run_failed"))["on"] is False
    sentence = f'"{FAILED}" is now held back. Your phone won\'t tell you about these.'
    got = [(await _listed(api, i))["corrected"] for i in (first, second, held, other)]
    assert got == [sentence, sentence, None, None]
    assert (await _decide(api, clock, subjects=["job:4"]))["state"] == "held"


async def test_holding_back_a_news_kind_says_nothing_about_missing_it(api, clock):
    await _change(api, "job_done", on=True)
    buzz_id = (await _decide(api, clock, "job_done", ["job:1"]))["id"]
    await _correct(api, buzz_id)
    assert (await _listed(api, buzz_id))["corrected"] == '"A job finished" is now held back.'


@pytest.mark.parametrize(
    ("kind", "name"),
    [("job_done", "A job finished"), ("session_quiet", "A session went quiet")],
)
async def test_correcting_a_held_one_turns_its_kind_on(api, clock, kind, name):
    buzz_id = (await _decide(api, clock, kind, ["job:1"]))["id"]

    assert (await _correct(api, buzz_id)).status_code == 200

    assert await _settings(api, kind) == (True, None, False, None)
    assert (await _listed(api, buzz_id))["corrected"] == f'"{name}" now buzzes every time.'


async def test_turning_an_outage_kind_back_on_says_day_or_night(api, clock):
    await _change(api, "service_down", on=False)
    buzz_id = (await _decide(api, clock, "service_down", ["service:a"]))["id"]
    await _correct(api, buzz_id)
    assert (await _listed(api, buzz_id))["corrected"] == (
        '"A service is down" now buzzes every time, day or night.'
    )


async def test_correcting_a_held_repeat_makes_it_daily(api, clock):
    await _decide(api, clock, subjects=["job:1"])
    held = (await _decide(api, clock, subjects=["job:1"]))["id"]
    await _decide(api, clock, subjects=["job:2"])
    held_too = (await _decide(api, clock, subjects=["job:2"]))["id"]

    await _correct(api, held)

    assert await _settings(api, "run_failed") == (True, "daily", False, None)
    sentence = f'"{FAILED}" now buzzes once a day until it\'s fixed.'
    assert [(await _listed(api, i))["corrected"] for i in (held, held_too)] == [sentence] * 2

    assert (await _undo(api, held)).status_code == 200
    assert await _settings(api, "run_failed") == (True, "worse", False, None)
    assert [(await _listed(api, i))["corrected"] for i in (held, held_too)] == [None] * 2


async def test_correcting_a_muted_one_unmutes_and_undo_mutes_again(api, clock):
    await _change(api, "run_failed", muted=True)
    muted = await _settings(api, "run_failed")
    buzz_id = (await _decide(api, clock))["id"]
    clock.at = NOON + HOUR

    await _correct(api, buzz_id)
    assert await _settings(api, "run_failed") == (True, "worse", False, None)
    assert (await _listed(api, buzz_id))["corrected"] == (
        f'"{FAILED}" now buzzes once, until it works again.'
    )

    await _undo(api, buzz_id)
    assert await _settings(api, "run_failed") == muted


async def test_undoing_a_held_back_kind_keeps_its_earlier_settings(api, clock):
    await _change(api, "run_failed", repeats="daily", at_night=True)
    before = await _settings(api, "run_failed")
    buzz_id = (await _decide(api, clock))["id"]
    await _correct(api, buzz_id)

    assert (await _undo(api, buzz_id)).status_code == 200

    assert await _settings(api, "run_failed") == before
    assert (await _listed(api, buzz_id))["corrected"] is None
    assert (await _decide(api, clock, subjects=["job:2"]))["state"] == "buzzed"


async def test_a_newer_change_to_the_kind_clears_the_correction(api, clock):
    buzz_id = (await _decide(api, clock))["id"]
    await _correct(api, buzz_id)

    await _change(api, "run_failed", at_night=True)

    assert (await _listed(api, buzz_id))["corrected"] is None
    assert (await _undo(api, buzz_id)).status_code == 409
    assert await _settings(api, "run_failed") == (False, "worse", True, None)


async def test_a_newer_correction_of_the_kind_clears_the_older_one(api, clock):
    buzzed = (await _decide(api, clock))["id"]
    held = (await _decide(api, clock))["id"]
    await _correct(api, buzzed)

    await _correct(api, held)

    assert (await _listed(api, buzzed))["corrected"] is None
    assert (await _undo(api, buzzed)).status_code == 409
    assert (await _undo(api, held)).status_code == 200
    assert await _settings(api, "run_failed") == (False, "worse", False, None)


async def test_a_change_to_another_kind_keeps_the_correction(api, clock):
    buzz_id = (await _decide(api, clock))["id"]
    await _correct(api, buzz_id)
    await _change(api, "question", on=False)
    assert (await _listed(api, buzz_id))["corrected"] is not None
    assert (await _undo(api, buzz_id)).status_code == 200


async def test_undoing_what_was_never_corrected_is_409(api, clock):
    buzz_id = (await _decide(api, clock))["id"]
    assert (await _undo(api, buzz_id)).status_code == 409


async def test_correcting_an_unknown_id_is_404(api, clock):
    await _decide(api, clock)
    unknown = str(uuid.UUID(int=404))
    assert (await _correct(api, unknown)).status_code == 404
    assert (await _undo(api, unknown)).status_code == 404


async def test_a_change_answers_the_whole_week_and_is_stored(api, db, clock):
    await _decide(api, clock)
    answer = await _change(api, "run_failed", on=False)
    assert answer == await _week(api)
    row = await db.fetchrow("SELECT * FROM buzz_kinds WHERE kind = 'run_failed'")
    assert (row["on"], row["changed_at"]) == (False, clock.at)


async def test_changes_add_up(api, clock):
    await _change(api, "run_failed", repeats="daily")
    await _change(api, "run_failed", at_night=True)
    await _change(api, "run_failed", on=False)
    assert await _settings(api, "run_failed") == (False, "daily", True, None)


async def test_muting_by_hand_turns_the_kind_off(api, db, clock):
    await _change(api, "merge_call", muted=True)

    kind = await _kind(api, "merge_call")
    assert (kind["on"], kind["when"]) == (False, "Muted itself, waits in Held back")
    assert datetime.fromisoformat(kind["muted_at"]) == NOON
    await _decide(api, clock, "merge_call", ["pr:o/r#1"])
    assert [(r["state"], r["why"]) for r in await _rows(db)] == [("held", MUTED)]


@pytest.mark.parametrize("change", [{"on": True}, {"on": False}, {"at_night": True}], ids=str)
async def test_any_other_change_ends_the_mute(api, change):
    await _change(api, "run_failed", muted=True)
    await _change(api, "run_failed", **change)
    assert (await _kind(api, "run_failed"))["muted_at"] is None


async def test_a_kind_allowed_at_night_buzzes_then(api, clock):
    await _change(api, "app_down", at_night=True)
    clock.at = NIGHT
    assert (await _decide(api, clock, "app_down", ["service:a"]))["state"] == "buzzed"


async def _ignored(api, clock, n: int, kind="run_failed") -> list[dict]:
    """n notices of one kind about different things, an hour apart, none opened."""
    answers = []
    for _ in range(n):
        answers.append(await _decide(api, clock, kind, [f"job:{uuid.uuid4()}"]))
        clock.at += HOUR
    return answers


async def test_a_burst_counts_as_one_time_left_alone(api, clock):
    burst = [await _decide(api, clock, subjects=[f"job:{n}"]) for n in range(5)]
    assert [(a["state"], a["warn"]) for a in burst] == [("buzzed", False)] * 5
    clock.at += HOUR
    answers = await _ignored(api, clock, 3)
    assert [(a["state"], a["warn"]) for a in answers] == [
        ("buzzed", False),
        ("buzzed", True),
        ("held", False),
    ]


async def test_the_third_buzz_warns_and_the_fourth_mutes_the_kind(api, db, clock):
    answers = await _ignored(api, clock, 5)

    assert [(a["state"], a["warn"]) for a in answers] == [
        ("buzzed", False),
        ("buzzed", False),
        ("buzzed", True),
        ("held", False),
        ("held", False),
    ]
    assert [r["why"] for r in await _rows(db)][3:] == [MUTED, MUTED]
    kind = await _kind(api, "run_failed")
    assert (kind["on"], kind["when"]) == (False, "Muted itself, waits in Held back")
    assert kind["muted_at"] is not None


async def test_a_kind_that_cannot_mute_keeps_buzzing(api, clock):
    answers = await _ignored(api, clock, 5, "question")
    assert [(a["state"], a["warn"]) for a in answers] == [("buzzed", False)] * 5


async def test_opening_one_starts_the_count_again(api, clock):
    url = "https://example.com/a"
    await _ignored(api, clock, 1)
    opened = (await _decide(api, clock, subjects=["job:o"], url=url))["id"]
    await _go(api, opened)
    answers = await _ignored(api, clock, 3)
    assert [(a["state"], a["warn"]) for a in answers] == [
        ("buzzed", False),
        ("buzzed", False),
        ("buzzed", True),
    ]


async def test_one_that_cleared_was_not_left_alone(api, clock):
    await _ignored(api, clock, 1)
    await _decide(api, clock, subjects=["job:fixed"])
    await _clear(api, "job:fixed")
    answers = await _ignored(api, clock, 3)
    assert [a["warn"] for a in answers] == [False, False, True]


async def test_held_repeats_do_not_count_as_left_alone(api, clock):
    await _states(api, clock, 5)
    [answer] = await _ignored(api, clock, 1)
    assert (answer["state"], answer["warn"]) == ("buzzed", False)


async def test_a_change_to_the_kind_starts_the_count_again(api, clock):
    await _ignored(api, clock, 2)
    await _change(api, "run_failed", at_night=True)
    answers = await _ignored(api, clock, 3)
    assert [a["warn"] for a in answers] == [False, False, True]


async def test_one_morning_message_counts_once_however_many_it_lists(api, clock, gateway, morning):
    clock.at = NIGHT
    await _ignored(api, clock, 3)
    await _at_seven(clock, morning)
    clock.at = NOON

    answers = await _ignored(api, clock, 3)

    assert [(a["state"], a["warn"]) for a in answers] == [
        ("buzzed", False),
        ("buzzed", True),
        ("held", False),
    ]


@pytest.mark.parametrize("waiting", [1, 2, 20])
async def test_a_morning_message_warns_before_the_kind_mutes(api, clock, gateway, morning, waiting):
    clock.at = NIGHT - 2 * DAY + 12 * HOUR
    await _ignored(api, clock, 2)
    clock.at = NIGHT
    for n in range(waiting):
        subjects = [f"job:night{n}"]
        await _decide(api, clock, subjects=subjects, title="A job " * 8, message="x" * 500)

    await _at_seven(clock, morning)

    warning = f"Leave this alone too and these go quiet: {FAILED}."
    message = gateway.phone[-1]["message"]
    assert message.splitlines()[-1] == warning
    assert len(message) <= 300
    assert waiting < 20 or " more\n" in message
    clock.at = NOON
    assert (await _decide(api, clock, subjects=["job:next"]))["state"] == "held"


async def test_a_morning_message_does_not_warn_without_need(api, clock, gateway, morning):
    clock.at = NIGHT
    await _decide(api, clock)
    await _at_seven(clock, morning)
    assert gateway.phone[-1]["message"] == "boom"


async def test_a_kind_turned_back_on_after_muting_buzzes(api, clock):
    await _ignored(api, clock, 4)
    await _change(api, "run_failed", on=True)
    [answer] = await _ignored(api, clock, 1)
    assert (answer["state"], answer["warn"]) == ("buzzed", False)


def _url_of(message: dict) -> str | None:
    return message.get("url") or (message.get("refs") or {}).get("url")


async def test_one_waiting_is_sent_as_itself(api, db, clock, gateway, morning):
    clock.at = NIGHT
    url = "https://example.com/run/1"
    buzz_id = (await _decide(api, clock, refs={"automation": "1"}, url=url))["id"]

    await _at_seven(clock, morning)

    [sent] = gateway.phone
    assert (sent["buzz_id"], sent["kind"]) == (buzz_id, "run_failed")
    assert (sent["title"], sent["message"]) == ("Brief failed", "boom")
    assert sent["refs"]["automation"] == "1"
    assert _url_of(sent) == f"/api/buzzes/{buzz_id}/go"
    row = await _row(db, buzz_id)
    assert (row["state"], row["buzzed_at"], row["at"]) == ("buzzed", SEVEN, NIGHT)


@pytest.mark.parametrize(
    ("kind", "at", "why"),
    [
        ("run_failed", NIGHT, "Something broke. Waited from 03:01"),
        (
            "question",
            datetime(2026, 12, 28, 23, 30, tzinfo=NY),
            "Something needs you. Waited from 23:30",
        ),
    ],
)
async def test_a_buzz_that_waited_says_since_when(api, clock, gateway, morning, kind, at, why):
    clock.at = at
    buzz_id = (await _decide(api, clock, kind))["id"]
    await _at_seven(clock, morning)
    buzz = await _listed(api, buzz_id)
    assert (buzz["state"], buzz["why"]) == ("buzzed", why)


async def test_several_waiting_go_as_one_message(api, db, clock, gateway, morning):
    clock.at = NIGHT
    ids = [
        (await _decide(api, clock, title="Brief failed"))["id"],
        (await _decide(api, clock, "app_down", ["service:a"], title="App down"))["id"],
    ]

    await _at_seven(clock, morning)

    [sent] = gateway.phone
    assert (sent["kind"], sent["title"]) == ("asked", "2 things from the night")
    assert sorted(sent["message"].splitlines()) == ["App down", "Brief failed"]
    assert sent["buzz_id"] in ids
    assert _url_of(sent) == f"/api/buzzes/{sent['buzz_id']}/go?all=1"
    assert [(r["state"], r["buzzed_at"]) for r in await _rows(db)] == [("buzzed", SEVEN)] * 2


async def test_opening_the_morning_message_opens_every_one_in_it(api, db, clock, gateway, morning):
    clock.at = datetime(2026, 12, 28, 14, 0, tzinfo=NY)
    other = (await _decide(api, clock, title="Earlier"))["id"]
    clock.at = NIGHT
    for kind in ("merge_call", "deploy_failed"):
        await _decide(api, clock, kind, [f"{kind}:a"])
    await _at_seven(clock, morning)

    buzz_id = gateway.phone[-1]["buzz_id"]
    response = await api.get(f"/buzzes/{buzz_id}/go", params={"all": 1})

    assert (response.status_code, response.headers["location"]) == (302, "/?page=system.buzzes")
    opened = {str(r["id"]): r["opened_at"] is not None for r in await _rows(db)}
    assert opened.pop(other) is False
    assert list(opened.values()) == [True, True]


async def test_the_morning_message_lists_what_broke_first(api, clock, gateway, morning):
    clock.at = NIGHT
    await _decide(api, clock, "question", ["job:q"], title="A question")
    await _decide(api, clock, "app_down", ["service:a"], title="App down")
    await _at_seven(clock, morning)
    assert gateway.phone[0]["message"].splitlines() == ["App down", "A question"]


async def test_several_outages_keep_the_urgency_of_one(api, clock, gateway, morning):
    clock.at = NIGHT
    for service in ("a", "b"):
        buzz_id = (await _decide(api, clock, "service_down", [f"service:{service}"]))["id"]
        await _unsent(api, buzz_id)
    await _at_seven(clock, morning, NIGHT + 5 * MINUTE)
    assert [p["kind"] for p in gateway.phone] == ["service_down"]


async def test_a_tap_by_day_does_not_speak_of_the_morning(api, clock):
    buzz_id = (await _decide(api, clock))["id"]
    await _unsent(api, buzz_id)
    await _correct(api, buzz_id)
    assert (await _listed(api, buzz_id))["corrected"] == "This one won't buzz."


async def test_several_that_waited_by_day_do_not_say_night(api, clock, gateway, morning):
    for n in range(2):
        buzz_id = (await _decide(api, clock, subjects=[f"job:{n}"]))["id"]
        await _unsent(api, buzz_id)
    await _at_seven(clock, morning, NOON + MINUTE)
    assert [p["title"] for p in gateway.phone] == ["2 things that waited"]


@pytest.mark.parametrize("tap", ["seen", "cleared"])
async def test_a_tap_while_the_message_goes_out_does_not_deny_it_buzzed(
    api, db, clock, gateway, morning, tap
):
    clock.at = NIGHT
    ids = [(await _decide(api, clock, subjects=[f"job:{n}"]))["id"] for n in range(2)]
    send = gateway.post

    async def post(url, json=None, **kwargs):
        answer = await send(url, json=json, **kwargs)
        if tap == "seen":
            await _correct(api, ids[0])
        else:
            await _clear(api, "job:0")
        return answer

    gateway.post = post
    await _at_seven(clock, morning)
    await _at_seven(clock, morning, SEVEN + MINUTE)

    assert len(gateway.phone) == 1
    assert [(r["state"], r["seen_at"], r["correction"]) for r in await _rows(db)] == [
        ("buzzed", None, None)
    ] * 2


async def test_a_long_night_says_how_many_more_there_were(api, db, clock, gateway, morning):
    clock.at = NIGHT
    for n in range(20):
        await _decide(api, clock, "app_down", [f"service:{n}"], title=f"App {n} " + "x" * 90)

    await _at_seven(clock, morning)

    [sent] = gateway.phone
    assert sent["title"] == "20 things from the night"
    lines = sent["message"].splitlines()
    assert len(sent["message"]) <= 300
    assert lines[-1] == f"and {20 - (len(lines) - 1)} more"
    assert [r["state"] for r in await _rows(db)] == ["buzzed"] * 20


async def test_nothing_waiting_sends_nothing(api, clock, gateway, morning):
    await _decide(api, clock)
    await _at_seven(clock, morning, NOON + DAY)
    assert gateway.asked == []


async def test_nothing_is_sent_while_still_quiet(api, db, clock, gateway, morning):
    clock.at = NIGHT
    await _decide(api, clock)
    await _at_seven(clock, morning, SEVEN - MINUTE)
    assert gateway.asked == []
    assert [r["state"] for r in await _rows(db)] == ["waiting"]


async def test_a_kind_turned_off_overnight_is_not_sent_at_seven(api, db, clock, gateway, morning):
    clock.at = NIGHT
    await _decide(api, clock)
    await _change(api, "run_failed", on=False)
    await _at_seven(clock, morning)

    assert gateway.phone == []
    assert [(r["state"], r["why"]) for r in await _rows(db)] == [("held", "You turned this off")]


async def test_a_kind_turned_off_overnight_is_no_longer_listed_as_waiting(api, clock):
    clock.at = NIGHT
    buzz_id = (await _decide(api, clock))["id"]
    await _change(api, "run_failed", on=False)

    listed = await _listed(api, buzz_id)

    assert (listed["state"], listed["why"]) == ("held", "You turned this off")
    assert listed["can_correct"] is False


async def test_a_buzz_that_waited_is_listed_at_the_time_it_buzzed(api, clock, gateway, morning):
    clock.at = NIGHT
    buzz_id = (await _decide(api, clock))["id"]
    await _at_seven(clock, morning)
    assert datetime.fromisoformat((await _listed(api, buzz_id))["at"]) == SEVEN


@pytest.mark.parametrize(("shown", "status"), [("waiting", 409), ("held", 409), ("buzzed", 200)])
async def test_a_correction_of_a_row_that_moved_on_changes_nothing(
    api, clock, gateway, morning, shown, status
):
    clock.at = NIGHT
    buzz_id = (await _decide(api, clock))["id"]
    await _at_seven(clock, morning)

    resp = await api.post(f"/buzzes/{buzz_id}/correct", json={"state": shown})

    assert resp.status_code == status
    assert (await _kind(api, "run_failed"))["on"] is (status == 409)


async def test_a_waiting_one_is_sent_once(api, clock, gateway, morning):
    clock.at = NIGHT
    await _decide(api, clock)
    await _at_seven(clock, morning)
    await _at_seven(clock, morning, SEVEN + MINUTE)
    assert len(gateway.phone) == 1


@pytest.mark.parametrize("count", [1, 2])
@pytest.mark.parametrize(
    "failure",
    [503, httpx.ConnectError("down"), httpx.ReadTimeout("slow")],
    ids=["503", "no connection", "timeout"],
)
async def test_a_send_the_gateway_did_not_take_is_tried_again(
    api, db, clock, gateway, morning, count, failure
):
    clock.at = NIGHT
    for n in range(count):
        await _decide(api, clock, "app_down", [f"service:{n}"])
    gateway.answer = failure

    await _at_seven(clock, morning)

    assert len(gateway.asked) >= 1 and gateway.phone == []
    assert [(r["state"], r["buzzed_at"]) for r in await _rows(db)] == [("waiting", None)] * count

    gateway.answer = 200
    await _at_seven(clock, morning, SEVEN + MINUTE)

    assert len(gateway.phone) == 1
    assert [(r["state"], r["buzzed_at"]) for r in await _rows(db)] == [
        ("buzzed", SEVEN + MINUTE)
    ] * count


def _bill(key: str, name: str, due: str) -> dict:
    return {
        "id": key,
        "name": name,
        "amount": 80.0,
        "frequency": "monthly",
        "due_date": due,
        "category": "utilities",
        "type": "bill",
        "variable_amount": False,
    }


def _task(key: str, title: str, due: str | None) -> dict:
    return {
        "id": key,
        "title": title,
        "status": "needsAction",
        "due": due and f"{due}T00:00:00.000Z",
        "notes": None,
        "list_name": "My Tasks",
    }


@pytest.fixture
def dates(gateway) -> Gateway:
    gateway.bills = [
        _bill("b0", "Water", "2026-12-29"),
        _bill("b1", "Electric", "2026-12-30"),
        _bill("b2", "Rent", "2026-12-31"),
    ]
    gateway.lists = {
        "home": [_task("t0", "Old one", "2026-12-28"), _task("t1", "Passport", "2026-12-29")],
        "work": [_task("t2", "Tomorrow", "2026-12-30"), _task("t3", "No date", None)],
    }
    return gateway


async def _at_nine(clock, morning, at: datetime = NINE) -> None:
    clock.at = at
    await morning.send_dates(at)


async def test_tomorrows_bill_and_todays_task_are_sent_at_nine(api, db, clock, dates, morning):
    await _at_nine(clock, morning)

    assert sorted(p["kind"] for p in dates.phone) == ["bill", "task"]
    said = {p["kind"]: f"{p['title']} {p['message']}" for p in dates.phone}
    assert "Electric" in said["bill"] and "Passport" in said["task"]
    rows = sorted(await _rows(db), key=lambda r: r["kind"])
    assert [(r["kind"], r["subjects"], r["state"]) for r in rows] == [
        ("bill", ["bill:b1:2026-12-30"], "buzzed"),
        ("task", ["task:t1:2026-12-29"], "buzzed"),
    ]


async def test_dates_are_sent_once(api, db, clock, dates, morning):
    for later in (timedelta(), MINUTE, 6 * HOUR):
        await _at_nine(clock, morning, NINE + later)
    assert len(dates.phone) == 2
    assert [r["times"] for r in await _rows(db)] == [1, 1]


async def test_dates_are_not_sent_before_nine(api, db, clock, dates, morning):
    await _at_nine(clock, morning, NINE - MINUTE)
    assert dates.phone == []
    assert await _rows(db) == []


async def test_dates_are_not_sent_late_in_the_evening(api, db, clock, dates, morning):
    await _at_nine(clock, morning, NOON.replace(hour=23))
    assert dates.phone == []
    assert await _rows(db) == []


async def test_a_bill_without_an_amount_is_still_sent(api, clock, dates, morning):
    dates.bills[1]["amount"] = None
    await _at_nine(clock, morning)
    [bill] = [p for p in dates.phone if p["kind"] == "bill"]
    assert "Electric" in bill["title"]
    assert "None" not in bill["message"] and "$" not in bill["message"]


async def test_a_date_whose_subject_has_a_row_is_skipped(api, clock, dates, morning):
    clock.at = NINE - HOUR
    await _decide(api, clock, "bill", ["bill:b1:2026-12-30"])
    await _at_nine(clock, morning)
    assert [p["kind"] for p in dates.phone] == ["task"]


async def test_dates_of_a_kind_turned_off_are_held_once(api, db, clock, dates, morning):
    await _change(api, "bill", on=False)
    await _at_nine(clock, morning)
    await _at_nine(clock, morning, NINE + MINUTE)

    assert [p["kind"] for p in dates.phone] == ["task"]
    [bill] = [r for r in await _rows(db) if r["kind"] == "bill"]
    assert (bill["state"], bill["times"]) == ("held", 1)
