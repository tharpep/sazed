"""Use counts on Postgres, with Sazed's clock frozen and a stand-in notes service."""

import asyncio
import datetime as datetime_module
import importlib
import pkgutil
import sys
import types
import uuid
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import asyncpg
import httpx
import pytest
import pytest_asyncio

from app import http_client
from app.config import settings
from app.main import app

NY = ZoneInfo("America/New_York")
TODAY = date(2026, 12, 30)
SECOND = timedelta(seconds=1)
FROZEN = ("app.use", "app.routers.use", "app.buzzes")
NO_NOTES = {"share": 0, "key": 0, "typed": 0, "link": 0}
NO_BUZZES = {"reached": 0, "opened": 0, "wrong": 0}


def ny(month: int, day: int, hour: int = 12, *, year: int = 2026) -> datetime:
    return datetime(year, month, day, hour, tzinfo=NY)


def dec(day: int, hour: int = 12) -> datetime:
    return ny(12, day, hour)


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


class _Like(type):
    """A stand-in class that real dates and datetimes still pass `isinstance` for."""

    def __instancecheck__(cls, obj) -> bool:
        return isinstance(obj, cls.__bases__[0])


class Clock:
    def __init__(self) -> None:
        self.at = dec(30)


def _load_use_modules() -> None:
    try:
        package = importlib.import_module("app.use")
    except ModuleNotFoundError:
        return
    for found in pkgutil.walk_packages(package.__path__, "app.use."):
        importlib.import_module(found.name)


@pytest.fixture
def clock(monkeypatch) -> Clock:
    """Sazed's own clock, reading `clock.at`, on a server that runs in UTC."""
    clock = Clock()

    class FrozenDatetime(datetime, metaclass=_Like):
        @classmethod
        def now(cls, tz=None):
            return clock.at.astimezone(tz) if tz else clock.at.astimezone(UTC).replace(tzinfo=None)

        @classmethod
        def utcnow(cls):
            return cls.now()

    class FrozenDate(date, metaclass=_Like):
        @classmethod
        def today(cls):
            return clock.at.astimezone(UTC).date()

    module = types.SimpleNamespace(**vars(datetime_module))
    module.datetime, module.date = FrozenDatetime, FrozenDate
    _load_use_modules()
    for name, loaded in list(sys.modules.items()):
        if not name.startswith(FROZEN):
            continue
        for attr, value in list(vars(loaded).items()):
            for real, fake in (
                (datetime_module, module),
                (datetime, FrozenDatetime),
                (date, FrozenDate),
            ):
                if value is real:
                    monkeypatch.setattr(loaded, attr, fake)
    return clock


class Notes:
    """The gateway's notes list: newest first, by folder, at most 200 a page."""

    def __init__(self) -> None:
        self.notes: list[dict] = []
        self.failure: int | type[httpx.HTTPError] | None = None

    def add(
        self,
        at: datetime,
        source: str | None,
        text: str = "an invented thought",
        folder: str = "inbox",
    ) -> None:
        self.notes.append(
            {
                "path": f"{folder}/note-{len(self.notes):04}.md",
                "folder": folder,
                "time": at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "source": source,
                "text": text,
            }
        )

    def _card(self, note: dict, full: bool) -> dict:
        text = note["text"].strip()
        card = {key: note[key] for key in ("path", "folder", "time", "source")}
        card |= {
            "title": text.splitlines()[0][:80],
            "excerpt": text[:600],
            "images": [],
            "topic": None,
            "filed": None,
            "pinned": False,
            "list": None,
        }
        if full:
            card["body"] = text
        return card

    def handle(self, request: httpx.Request) -> httpx.Response:
        if isinstance(self.failure, type):
            raise self.failure("the notes service is away", request=request)
        if self.failure:
            return httpx.Response(self.failure, json={"detail": "the notes service failed"})
        params = request.url.params
        if (request.method, request.url.path) == ("GET", "/vault/note"):
            for note in self.notes:
                if note["path"] == params["path"]:
                    return httpx.Response(200, json=self._card(note, True) | {"text": note["text"]})
        if (request.method, request.url.path) != ("GET", "/vault/notes"):
            return httpx.Response(404, json={"detail": "no such route"})
        folders = params.get_list("folder") or ["inbox", "notes", "claude"]
        limit, offset = int(params.get("limit", 50)), int(params.get("offset", 0))
        if not set(folders) <= {"inbox", "notes", "claude"} or not 1 <= limit <= 200 or offset < 0:
            return httpx.Response(422, json={"detail": "bad query"})
        found = sorted(
            (n for n in self.notes if n["folder"] in folders),
            key=lambda n: n["time"],
            reverse=True,
        )
        full = params.get("full", "").lower() in ("true", "1")
        page = [self._card(n, full) for n in found[offset : offset + limit]]
        return httpx.Response(200, json={"notes": page, "total": len(found)})


@pytest_asyncio.fixture
async def notes(monkeypatch):
    notes = Notes()
    async with httpx.AsyncClient(transport=httpx.MockTransport(notes.handle)) as client:
        monkeypatch.setattr(settings, "gateway_url", "http://gateway.test")
        monkeypatch.setattr(settings, "gateway_api_key", "k")
        monkeypatch.setattr(http_client, "_client", client)
        yield notes


@pytest.fixture
async def db(pool):
    await pool.execute("DELETE FROM page_opens")
    await pool.execute("DELETE FROM buzzes")
    await pool.execute("DELETE FROM buzz_kinds")
    return pool


@pytest_asyncio.fixture
async def api(db, clock, notes, monkeypatch):
    monkeypatch.setattr(settings, "api_key", "")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def post_open(api, page: str = "work:board", device: str = "phone") -> None:
    response = await api.post("/use/opens", json={"page": page, "device": device})
    assert (response.status_code, response.content) == (204, b""), response.text


async def week(api) -> dict:
    response = await api.get("/use")
    assert response.status_code == 200, response.text
    return response.json()


async def stored(db) -> list[tuple]:
    rows = await db.fetch("SELECT day, page, device, opens FROM page_opens ORDER BY 1, 2, 3")
    return [tuple(row) for row in rows]


async def counted(db, day: date, page: str = "work:board", device: str = "phone", opens=1):
    await db.execute(
        "INSERT INTO page_opens (day, page, device, opens) VALUES ($1, $2, $3, $4)",
        day,
        page,
        device,
        opens,
    )


async def buzz(
    db,
    at: datetime,
    *,
    sent: datetime | None | str = "at once",
    opened: datetime | None = None,
    corrected: bool = False,
    kind: str = "run_failed",
) -> None:
    """A row of `buzzes`: first asked for at `at`; `sent` None means it never reached the phone."""
    sent = at if sent == "at once" else sent
    await db.execute(
        "INSERT INTO buzzes (id, at, last_at, kind, title, message, state, why, buzzed_at,"
        " opened_at, correction) VALUES ($1, $2, $2, $7, 'Invented run failed', 'boom',"
        " $3, 'invented', $4, $5, $6::jsonb)",
        uuid.uuid4(),
        at,
        "buzzed" if sent else "held",
        sent,
        opened,
        '{"sentence": "Held back from now on."}' if corrected else None,
        kind,
    )


def zeros(**seen: int) -> dict[str, int]:
    return {"phone": 0, "pc": 0, "wall": 0} | seen


async def test_page_opens_holds_a_day_a_page_a_device_and_a_count_and_nothing_else(db):
    columns = await db.fetch(
        "SELECT column_name, data_type FROM information_schema.columns"
        " WHERE table_name = 'page_opens'"
    )
    assert {r["column_name"]: r["data_type"] for r in columns} == {
        "day": "date",
        "page": "text",
        "device": "text",
        "opens": "integer",
    }


async def test_page_opens_keeps_one_row_for_a_day_page_and_device(db):
    await counted(db, TODAY)
    with pytest.raises(asyncpg.UniqueViolationError):
        await counted(db, TODAY)


async def test_page_opens_takes_no_other_device(db):
    with pytest.raises(asyncpg.CheckViolationError):
        await counted(db, TODAY, device="tablet")


async def test_an_open_adds_one_to_todays_row_for_its_page_and_device(api, db):
    await post_open(api)
    await post_open(api)
    await post_open(api, device="pc")
    await post_open(api, page="display", device="wall")
    assert await stored(db) == [
        (TODAY, "display", "wall", 1),
        (TODAY, "work:board", "pc", 1),
        (TODAY, "work:board", "phone", 2),
    ]


@pytest.mark.parametrize(
    "page", ["display", "a:b", "zzz:not-a-page-yet", "a" * 20 + ":" + "b" * 30]
)
async def test_any_page_of_the_right_shape_is_counted(api, db, page):
    await post_open(api, page=page)
    assert await stored(db) == [(TODAY, page, "phone", 1)]


async def test_opens_that_arrive_at_once_all_count(api, db):
    await asyncio.gather(*(post_open(api) for _ in range(25)))
    assert await stored(db) == [(TODAY, "work:board", "phone", 25)]


@pytest.mark.parametrize(
    ("at", "day"),
    [
        (utc("2026-12-30T04:59:59"), date(2026, 12, 29)),
        (utc("2026-12-30T05:00:00"), date(2026, 12, 30)),
        (utc("2027-03-14T04:59:59"), date(2027, 3, 13)),
        (utc("2027-03-14T05:00:00"), date(2027, 3, 14)),
        (utc("2027-03-15T03:59:59"), date(2027, 3, 14)),
        (utc("2027-03-15T04:00:00"), date(2027, 3, 15)),
        (utc("2027-11-07T03:59:59"), date(2027, 11, 6)),
        (utc("2027-11-07T04:00:00"), date(2027, 11, 7)),
        (utc("2027-11-08T04:59:59"), date(2027, 11, 7)),
        (utc("2027-11-08T05:00:00"), date(2027, 11, 8)),
    ],
    ids=[
        "winter-last-second",
        "winter-midnight",
        "spring-eve-last-second",
        "spring-day-starts-in-est",
        "spring-day-ends-in-edt",
        "after-spring-midnight",
        "autumn-eve-last-second",
        "autumn-day-starts-in-edt",
        "autumn-day-ends-in-est",
        "after-autumn-midnight",
    ],
)
async def test_an_open_counts_on_the_day_it_is_in_new_york(api, db, clock, at, day):
    clock.at = at
    await post_open(api)
    assert [row[0] for row in await stored(db)] == [day]
    assert (await week(api))["to"] == day.isoformat()


async def test_now_is_the_last_seven_days_and_before_the_seven_before_them(api, db):
    for bit, day in enumerate((16, 17, 23, 24, 30)):
        await counted(db, date(2026, 12, day), opens=1 << bit)

    body = await week(api)

    assert (body["from"], body["to"]) == ("2026-12-24", "2026-12-30")
    assert body["opens"] == {
        "now": {"work:board": zeros(phone=8 + 16)},
        "before": {"work:board": zeros(phone=2 + 4)},
    }


async def test_each_page_shows_its_devices_apart_and_only_in_weeks_it_was_opened(api, db):
    await counted(db, date(2026, 12, 10), page="old:page")
    await counted(db, date(2026, 12, 18), page="last:week", device="pc", opens=2)
    await counted(db, date(2026, 12, 25), opens=3)
    await counted(db, date(2026, 12, 26), opens=4)
    await counted(db, date(2026, 12, 26), device="pc", opens=5)
    await counted(db, date(2026, 12, 29), page="display", device="wall", opens=6)

    assert (await week(api))["opens"] == {
        "now": {"work:board": zeros(phone=7, pc=5), "display": zeros(wall=6)},
        "before": {"last:week": zeros(pc=2)},
    }


async def test_with_nothing_counted_the_week_is_empty_and_starts_today(api):
    body = await week(api)
    assert body["opens"] == {"now": {}, "before": None}
    assert (body["from"], body["to"]) == ("2026-12-30", "2026-12-30")


@pytest.mark.parametrize(
    ("first", "from_day", "has_before"),
    [
        (date(2026, 12, 30), "2026-12-30", False),
        (date(2026, 12, 28), "2026-12-28", False),
        (date(2026, 12, 25), "2026-12-25", False),
        (date(2026, 12, 24), "2026-12-24", False),
        (date(2026, 12, 23), "2026-12-24", False),
        (date(2026, 12, 18), "2026-12-24", False),
        (date(2026, 12, 17), "2026-12-24", True),
        (date(2026, 12, 1), "2026-12-24", True),
    ],
)
async def test_while_counting_is_young_the_week_claims_only_what_was_counted(
    api, db, first, from_day, has_before
):
    await counted(db, first)
    body = await week(api)
    assert body["from"] == from_day
    assert (body["opens"]["before"] is not None) is has_before


async def test_a_counted_week_with_no_opens_before_is_empty_rather_than_missing(api, db):
    await counted(db, date(2026, 12, 1))
    await counted(db, TODAY)
    assert (await week(api))["opens"]["before"] == {}


async def test_an_open_shows_at_once_and_reading_the_week_changes_nothing(api, db):
    await post_open(api)
    assert (await week(api))["opens"]["now"] == {"work:board": zeros(phone=1)}
    await post_open(api)
    rows = await stored(db)

    assert (await week(api))["opens"]["now"] == {"work:board": zeros(phone=2)}
    assert await stored(db) == rows


async def test_the_four_ways_of_saving_a_note_never_overlap(api, notes):
    link = "https://example.test/an-article"
    notes.add(dec(30), "iphone", "call the plumber")
    notes.add(dec(30), "iphone", link)
    for _ in range(3):
        notes.add(dec(29), "pc", "water the plants")
    notes.add(dec(29), "pc", link)
    for text in ("a plain thought", f"read {link}", f"{link}\n\nfor the shed roof"):
        notes.add(dec(28), "console", text)
    notes.add(dec(27), "console", link)
    notes.add(dec(27), "console", f"  {link}?page=2#top \n")

    assert (await week(api))["notes"]["now"] == {"share": 2, "key": 4, "typed": 3, "link": 2}


async def test_a_note_from_any_other_source_is_left_out(api, notes):
    for source in ("claude", "email", "watch", "", None):
        notes.add(dec(30), source)
        notes.add(dec(30), source, "https://example.test/x")
    notes.add(dec(30), "pc")

    assert (await week(api))["notes"]["now"] == NO_NOTES | {"key": 1}


async def test_only_pryces_own_folders_are_counted(api, notes):
    notes.add(dec(30), "iphone", folder="inbox")
    notes.add(dec(30), "iphone", folder="notes")
    notes.add(dec(30), "iphone", folder="claude")
    notes.add(dec(1), "iphone", folder="claude")

    found = (await week(api))["notes"]

    assert found == {"now": NO_NOTES | {"share": 2}, "before": None}


async def test_notes_fall_in_the_week_of_their_new_york_day(api, clock, notes):
    clock.at = dec(30, 23)
    notes.add(dec(17, 0) - SECOND, "console")
    notes.add(dec(17, 0), "iphone")
    notes.add(dec(24, 0) - SECOND, "iphone")
    notes.add(dec(24, 0), "pc")
    notes.add(dec(30, 22), "pc")

    assert (await week(api))["notes"] == {
        "now": NO_NOTES | {"key": 2},
        "before": NO_NOTES | {"share": 2},
    }


async def test_the_notes_weeks_hold_across_the_clock_change(api, clock, notes):
    clock.at = ny(3, 20, year=2027)
    notes.add(utc("2027-03-14T04:59:59"), "iphone")
    notes.add(utc("2027-03-14T05:00:00"), "pc")
    notes.add(utc("2027-03-07T04:59:59"), "console")
    notes.add(utc("2027-03-07T05:00:00"), "console")

    found = (await week(api))["notes"]

    assert found == {
        "now": NO_NOTES | {"key": 1},
        "before": NO_NOTES | {"share": 1, "typed": 1},
    }


async def test_there_is_no_week_before_until_a_counted_note_is_older_than_it(api, notes):
    notes.add(dec(30), "pc")
    notes.add(dec(19), "pc")
    notes.add(dec(2), "email")

    assert (await week(api))["notes"] == {"now": NO_NOTES | {"key": 1}, "before": None}

    notes.add(dec(10), "iphone")
    assert (await week(api))["notes"]["before"] == NO_NOTES | {"key": 1}


async def test_every_note_of_both_weeks_counts_past_the_notes_services_page(api, notes):
    for n in range(230):
        notes.add(dec(30) - timedelta(minutes=n), "pc")
    for n in range(210):
        notes.add(dec(20) - timedelta(minutes=n), "iphone")
    notes.add(dec(3), "console")

    assert (await week(api))["notes"] == {
        "now": NO_NOTES | {"key": 230},
        "before": NO_NOTES | {"share": 210},
    }


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ReadTimeout, 500, 503, 401])
async def test_the_rest_still_comes_when_the_notes_service_fails(api, db, notes, failure):
    notes.failure = failure
    await counted(db, TODAY)
    await buzz(db, dec(29))

    body = await week(api)

    assert body["notes"] is None
    assert body["opens"]["now"] == {"work:board": zeros(phone=1)}
    assert body["buzzes"]["now"] == NO_BUZZES | {"reached": 1}
    assert (body["from"], body["to"]) == ("2026-12-30", "2026-12-30")


async def test_a_notes_service_that_never_answers_does_not_hold_up_the_rest(api, db, monkeypatch):
    async def hang(**_):
        await asyncio.Event().wait()

    monkeypatch.setattr("app.use.service.notes.list_notes", hang)
    monkeypatch.setattr("app.use.service.NOTES_WAIT_S", 0.05)
    await counted(db, TODAY)

    body = await asyncio.wait_for(week(api), 5)

    assert body["notes"] is None
    assert body["opens"]["now"] == {"work:board": zeros(phone=1)}


async def test_reached_is_what_buzzed_in_the_week_and_opened_is_those_of_them_opened(api, db):
    await buzz(db, dec(29), opened=dec(29, 13))
    await buzz(db, dec(28))
    await buzz(db, dec(28), sent=None)
    await buzz(db, dec(23, 22), sent=dec(24, 7))
    await buzz(db, dec(22), opened=dec(28))
    await buzz(db, dec(10))

    assert (await week(api))["buzzes"] == {
        "now": {"reached": 3, "opened": 1, "wrong": 0},
        "before": {"reached": 1, "opened": 1, "wrong": 0},
    }


async def test_wrong_is_what_was_first_asked_in_the_week_and_carries_a_correction(api, db):
    await buzz(db, dec(29), corrected=True)
    await buzz(db, dec(29), sent=None, corrected=True)
    await buzz(db, dec(23, 22), sent=dec(24, 7), corrected=True, kind="deploy_failed")
    await buzz(db, dec(10))

    found = (await week(api))["buzzes"]

    assert found["now"] == {"reached": 2, "opened": 0, "wrong": 2}
    assert found["before"] == {"reached": 0, "opened": 0, "wrong": 1}


async def test_the_buzz_weeks_turn_at_new_york_midnight(api, db, clock):
    clock.at = dec(30, 23)
    await buzz(db, dec(17, 0) - SECOND, corrected=True)
    await buzz(db, dec(17, 0))
    await buzz(db, dec(24, 0) - SECOND, corrected=True)
    await buzz(db, dec(24, 0))
    await buzz(db, dec(30, 22))

    assert (await week(api))["buzzes"] == {
        "now": {"reached": 2, "opened": 0, "wrong": 0},
        "before": {"reached": 2, "opened": 0, "wrong": 1},
    }


async def test_the_buzz_weeks_hold_across_the_clock_change(api, db, clock):
    clock.at = ny(3, 20, year=2027)
    await buzz(db, utc("2027-03-14T04:59:59"))
    await buzz(db, utc("2027-03-14T05:00:00"), corrected=True)
    await buzz(db, utc("2027-03-07T04:59:59"))

    assert (await week(api))["buzzes"] == {
        "now": {"reached": 1, "opened": 0, "wrong": 1},
        "before": {"reached": 1, "opened": 0, "wrong": 0},
    }


async def test_there_is_no_week_of_buzzes_before_until_the_oldest_is_old_enough(api, db):
    await buzz(db, dec(29))
    await buzz(db, dec(19))
    assert (await week(api))["buzzes"] == {"now": NO_BUZZES | {"reached": 1}, "before": None}

    await buzz(db, dec(10))
    assert (await week(api))["buzzes"]["before"] == NO_BUZZES | {"reached": 1}


async def test_a_buzz_corrected_and_then_undone_is_not_wrong(api):
    notice = {
        "kind": "run_failed",
        "subjects": ["automation:invented"],
        "title": "Invented run failed",
        "message": "boom",
    }
    asked = (await api.post("/buzzes/decide", json=notice)).json()
    assert asked["state"] == "buzzed"

    corrected = await api.post(f"/buzzes/{asked['id']}/correct")
    assert corrected.status_code == 200, corrected.text
    assert (await week(api))["buzzes"]["now"] == {"reached": 1, "opened": 0, "wrong": 1}

    undone = await api.delete(f"/buzzes/{asked['id']}/correct")
    assert undone.status_code == 200, undone.text
    assert (await week(api))["buzzes"]["now"] == {"reached": 1, "opened": 0, "wrong": 0}


async def asked_for(db, state: str, kind: str = "run_failed", day: int = 29) -> uuid.UUID:
    buzz_id = uuid.uuid4()
    await db.execute(
        "INSERT INTO buzzes (id, at, last_at, kind, title, message, state, why, buzzed_at)"
        " VALUES ($1, $2, $2, $3, 'Invented run failed', 'boom', $4, 'invented', $5)",
        buzz_id,
        dec(day),
        kind,
        state,
        dec(day) if state == "buzzed" else None,
    )
    return buzz_id


async def press_wrong(api, buzz_id: uuid.UUID) -> None:
    response = await api.post(f"/buzzes/{buzz_id}/correct")
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("state", ["buzzed", "held"])
async def test_one_press_that_marks_every_row_of_a_kind_and_state_is_wrong_once(api, db, state):
    rows = [await asked_for(db, state) for _ in range(3)]

    await press_wrong(api, rows[0])

    assert (await week(api))["buzzes"]["now"]["wrong"] == 1


async def test_one_press_that_marks_rows_of_both_weeks_counts_in_the_newest_rows_week(api, db):
    await asked_for(db, "buzzed", day=10)
    await asked_for(db, "buzzed", day=20)
    newest = await asked_for(db, "buzzed", day=29)

    await press_wrong(api, newest)

    found = (await week(api))["buzzes"]
    assert (found["now"]["wrong"], found["before"]["wrong"]) == (1, 0)


async def test_a_press_on_each_of_two_kinds_is_wrong_twice(api, db):
    for kind in ("run_failed", "deploy_failed"):
        rows = [await asked_for(db, "buzzed", kind) for _ in range(2)]
        await press_wrong(api, rows[0])

    assert (await week(api))["buzzes"]["now"]["wrong"] == 2


async def test_waiting_rows_each_marked_count_one_each(api, db):
    for buzz_id in [await asked_for(db, "waiting") for _ in range(2)]:
        await press_wrong(api, buzz_id)

    assert (await week(api))["buzzes"]["now"]["wrong"] == 2
