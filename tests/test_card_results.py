"""A finished card's result, with no database: refusals, picture answers and the live board."""

import re
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

from app import db
from app.backlog import store as backlog
from app.board import live, work
from app.config import settings
from app.main import app
from tests.open_rows import report
from tests.test_board_live_summary import Stores, clock
from tests.test_board_live_summary import session as live_session

CARD = "00000000-0000-4000-8000-000000000000"
FINISH = {"card": CARD, "outcome": "shipped"}
CHANGED = "The gate now latches on its own."
NEW_KEYS = ("card", "pr", "result")
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 8
WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"\x00" * 8
CHUNK = 256 * 1024


def said(response) -> str:
    detail = response.json()["detail"]
    if isinstance(detail, str):
        return detail.lower()
    return " ".join(f"{'.'.join(map(str, e['loc']))} {e['msg']}" for e in detail).lower()


@pytest.fixture
async def http(monkeypatch):
    monkeypatch.setattr(settings, "api_key", "")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest.fixture
def finished(monkeypatch) -> AsyncMock:
    """`work.finish` faked, so a body the route accepts reaches it and one it refuses does not."""
    made = AsyncMock(return_value={})
    monkeypatch.setattr(work, "finish", made)
    return made


@pytest.mark.parametrize("outcome", ["paused", "dropped"])
@pytest.mark.parametrize(
    "result",
    [
        pytest.param({"changed": CHANGED}, id="changed"),
        pytest.param({"checks": ["Open the gate."]}, id="checks"),
        pytest.param({"changed": CHANGED, "checks": ["Open the gate."]}, id="both"),
    ],
)
async def test_a_paused_or_dropped_finish_takes_no_result(http, finished, outcome, result):
    body = {"card": CARD, "outcome": outcome, "note": "Stopped for now."} | result

    response = await http.post("/work/finish", json=body)

    assert response.status_code == 422, response.text
    assert re.search(rf"{outcome}|changed|checks|result", said(response))
    finished.assert_not_awaited()


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({}, id="no-changed"),
        pytest.param({"changed": None}, id="null-changed"),
        pytest.param({"changed": "   "}, id="blank-changed"),
    ],
)
async def test_checks_need_a_changed_in_the_same_call(http, finished, extra):
    body = FINISH | {"checks": ["Open the gate."]} | extra

    response = await http.post("/work/finish", json=body)

    assert response.status_code == 422, response.text
    assert "changed" in said(response)
    finished.assert_not_awaited()


@pytest.mark.parametrize(
    ("result", "named"),
    [
        pytest.param({"changed": "x" * 301}, "changed", id="changed-301"),
        pytest.param({"changed": CHANGED, "checks": ["a", "b", "c", "d"]}, "check", id="four"),
        pytest.param({"changed": CHANGED, "checks": [""]}, "check", id="empty-check"),
        pytest.param({"changed": CHANGED, "checks": ["ok", "   "]}, "check", id="blank-check"),
        pytest.param({"changed": CHANGED, "checks": ["x" * 161]}, "check", id="check-161"),
        pytest.param({"changed": "a\x00b"}, "changed", id="changed-nul"),
        pytest.param({"changed": CHANGED, "checks": ["a\x00b"]}, "check", id="check-nul"),
    ],
)
async def test_a_result_outside_its_limits_is_refused_by_name(http, finished, result, named):
    response = await http.post("/work/finish", json=FINISH | result)

    assert response.status_code == 422, response.text
    assert named in said(response)
    finished.assert_not_awaited()


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(FINISH | {"changed": "x" * 300}, id="changed-300"),
        pytest.param(
            FINISH | {"changed": CHANGED, "checks": ["x" * 160] * 3}, id="three-checks-of-160"
        ),
        pytest.param(
            FINISH | {"changed": CHANGED, "checks": ["  " + "x" * 160 + "  ", "y"]},
            id="length-is-counted-stripped",
        ),
        pytest.param(
            {"card": CARD, "outcome": "in_review", "pr": "someone/garden#7", "changed": CHANGED},
            id="in-review",
        ),
        pytest.param(
            {"card": CARD, "outcome": "paused", "note": "Later.", "changed": None, "checks": None},
            id="paused-with-nulls",
        ),
    ],
)
async def test_a_result_inside_its_limits_is_accepted(http, finished, body):
    response = await http.post("/work/finish", json=body)

    assert response.status_code == 200, response.text
    finished.assert_awaited_once()


class AnyRow:
    """A row that answers the stored picture under whatever name it is asked for."""

    def __init__(self, picture: bytes) -> None:
        self.picture = picture

    def __getitem__(self, key):
        return self.picture

    def get(self, key, default=None):
        return self.picture


class PicturePool:
    """A pool with one card and at most one stored picture, noting any bytes it is handed."""

    def __init__(self, picture: bytes | None = None) -> None:
        self.picture = picture
        self.written: list[bytes] = []

    def _note(self, args) -> None:
        self.written += [bytes(a) for a in args if isinstance(a, bytes | bytearray)]

    async def fetch(self, sql, *args):
        row = await self.fetchrow(sql, *args)
        return [] if row is None else [row]

    async def fetchrow(self, sql, *args):
        self._note(args)
        if "card_results" not in sql:
            return {"id": uuid.UUID(CARD)}
        return None if self.picture is None else AnyRow(self.picture)

    async def fetchval(self, sql, *args):
        self._note(args)
        return self.picture if "card_results" in sql else uuid.UUID(CARD)

    async def execute(self, sql, *args):
        self._note(args)
        return "INSERT 0 1"

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        yield


def pictured(monkeypatch, picture: bytes | None = None) -> PicturePool:
    pool = PicturePool(picture)
    monkeypatch.setattr(db, "_pool", pool)
    item = {"id": uuid.UUID(CARD), "title": "Hang the gate", "status": "approved"}
    monkeypatch.setattr(backlog, "get_item", AsyncMock(return_value=item))
    return pool


def address(when: str = "before", card: str = CARD) -> str:
    return f"/work/{card}/pictures/{when}"


@pytest.mark.parametrize("method", ["PUT", "GET"])
async def test_both_picture_routes_need_the_key(http, monkeypatch, method):
    pool = pictured(monkeypatch, PNG)
    monkeypatch.setattr(settings, "api_key", "s3cret-key")

    response = await http.request(method, address(), content=PNG if method == "PUT" else None)

    assert response.status_code == 401
    assert pool.written == []


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"GIF89a" + b"\x00" * 8, id="gif"),
        pytest.param(b"<svg xmlns='http://www.w3.org/2000/svg'/>", id="svg"),
        pytest.param(b"<!doctype html><script></script>", id="html"),
        pytest.param(b"RIFF\x10\x00\x00\x00WAVEfmt " + b"\x00" * 8, id="riff-not-webp"),
        pytest.param(b"\x89PN", id="cut-short-png"),
    ],
)
async def test_a_file_that_is_no_picture_is_415_whatever_its_header_says(
    http, monkeypatch, content
):
    pool = pictured(monkeypatch)

    response = await http.put(address(), content=content, headers={"Content-Type": "image/png"})

    assert response.status_code == 415, response.text
    assert said(response)
    assert pool.written == []


async def test_an_empty_picture_is_422(http, monkeypatch):
    pool = pictured(monkeypatch)

    response = await http.put(address(), content=b"", headers={"Content-Type": "image/png"})

    assert response.status_code == 422, response.text
    assert said(response)
    assert pool.written == []


async def test_a_picture_over_2_mb_is_413(http, monkeypatch):
    pool = pictured(monkeypatch)

    response = await http.put(address(), content=PNG + b"\x00" * 2_200_000)

    assert response.status_code == 413, response.text
    assert said(response)
    assert pool.written == []


async def test_a_picture_is_measured_while_it_is_read(http, monkeypatch):
    pool = pictured(monkeypatch)
    sent: list[int] = []

    async def chunks():
        for n in range(40):
            sent.append(n)
            yield PNG + b"\x00" * CHUNK if n == 0 else b"\x00" * CHUNK

    response = await http.put(address(), content=chunks())

    assert response.status_code == 413, response.text
    assert len(sent) <= 12
    assert pool.written == []


@pytest.mark.parametrize(
    ("picture", "media_type"),
    [(PNG, "image/png"), (JPEG, "image/jpeg"), (WEBP, "image/webp")],
    ids=["png", "jpeg", "webp"],
)
async def test_a_picture_is_served_with_its_sniffed_type_and_headers(
    http, monkeypatch, picture, media_type
):
    pictured(monkeypatch, picture)

    response = await http.get(address("after") + "?v=1")

    assert response.status_code == 200, response.text
    assert response.content == picture
    assert response.headers["content-type"] == media_type
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "private, max-age=31536000, immutable"


@pytest.mark.parametrize("card", [CARD, f"item:{CARD}"], ids=["bare", "prefixed"])
async def test_a_card_with_no_picture_is_404(http, monkeypatch, card):
    pictured(monkeypatch)

    response = await http.get(address(card=card))

    assert response.status_code == 404
    assert response.json()["detail"] != "Not Found"


async def test_a_picture_is_before_or_after_and_nothing_else(http, monkeypatch):
    pool = pictured(monkeypatch)

    response = await http.put(address("during"), content=PNG)

    assert response.status_code in (404, 422)
    assert pool.written == []


class ResultsPool:
    """A database holding nothing, noting every statement on card_results and failing it if told."""

    def __init__(self, down: bool = False) -> None:
        self.down = down
        self.read: list[str] = []

    def _see(self, sql: str) -> None:
        if "card_results" in sql:
            self.read.append(" ".join(sql.split()))
            if self.down:
                raise RuntimeError("the results are down")

    async def fetch(self, sql, *args):
        self._see(sql)
        return []

    async def fetchrow(self, sql, *args):
        self._see(sql)

    async def fetchval(self, sql, *args):
        self._see(sql)

    @asynccontextmanager
    async def acquire(self):
        yield self


@pytest.fixture
def stores(monkeypatch) -> Stores:
    made = Stores(monkeypatch)
    made.fill()
    return made


async def test_every_recent_row_has_a_card_a_pr_and_a_result_null_when_there_is_none(stores):
    payload = await live.summary()

    rows = {r["kind"]: r for r in payload["recent"]}
    assert set(rows) == {"job", "automation", "session", "dispatch"}
    for kind, row in rows.items():
        assert {key: row[key] for key in NEW_KEYS} == dict.fromkeys(NEW_KEYS), kind
    assert payload["degraded"] == []


async def test_a_closed_report_titled_by_its_card_carries_that_card(stores):
    view = live_session("s1") | {
        "card": {"id": f"item:{CARD}", "title": "Draw the trail map", "stage": "doing"},
        "last_heard_at": clock.now() - timedelta(seconds=600),
    }
    stores.command = {"needs": [], "working": [], "sessions": [view], "plans_to_approve": []}
    stores.reports = [report("s1", name=None, is_open=False, heard=120, device=5, now=clock.now())]

    payload = await live.summary()

    (row,) = [r for r in payload["recent"] if r["id"] == "s1"]
    assert (row["title"], row["card"]) == ("Draw the trail map", CARD)


async def test_a_failed_read_of_results_is_named_recent_and_the_rows_still_show(
    stores, monkeypatch
):
    healthy = await live.summary()
    monkeypatch.setattr(db, "_pool", ResultsPool(down=True))

    payload = await live.summary()

    assert payload["degraded"] == ["recent"]
    assert [r["id"] for r in payload["recent"]] == [r["id"] for r in healthy["recent"]]
    assert [r["result"] for r in payload["recent"]] == [None] * len(healthy["recent"])
    assert payload["running"] == healthy["running"]
    assert payload["needs_you"] == healthy["needs_you"]


async def test_the_live_board_reads_results_once_and_never_the_picture_bytes(stores, monkeypatch):
    pool = ResultsPool()
    monkeypatch.setattr(db, "_pool", pool)

    await live.summary()

    [sql] = pool.read
    rest = re.sub(r"(\w+\.)?\b(before|after)\s+is\s+not\s+null(\s+as\s+\w+)?", "", sql, flags=re.I)
    assert not re.search(r"\b(before|after)\b|\.\*|select\s+\*", rest, flags=re.I), sql


def test_a_card_gets_its_own_row_when_the_row_carrying_it_is_cut():
    now = datetime(2027, 1, 1, 12, tzinfo=UTC)

    def entry(name: str, hours: float, card: str | None = None) -> dict:
        return {"id": name, "card": card, "finished_at": now - timedelta(hours=hours)}

    others = [entry(f"run-{n}", n) for n in range(1, 8)]
    own = entry("card", 0.5, "x")

    kept = live._recent([*others, entry("job", 7.5, "x")], [own], now)
    cut = live._recent([*others, entry("run-8", 8), entry("job", 20, "x")], [own], now)

    assert [r["id"] for r in kept] == [*(f"run-{n}" for n in range(1, 8)), "job"]
    assert [r["id"] for r in cut] == ["card", *(f"run-{n}" for n in range(1, 8))]
