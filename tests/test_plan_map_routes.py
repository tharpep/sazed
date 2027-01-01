"""Plan maps (plan 31 v3, S2): migration 055, the map routes and chat's bounded plan_view.

Interface under test: `plans.patch_map(slug, *, ops, author, reason, expected_version)` and
`plans.get_map(slug, version=None)` both return `{"slug", "version", "map"}` (map resolved, or
None) and raise `plan_map.MapError` with its own status; the routes turn that status into the
response without reading its text.
"""

import itertools
import json
import re
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.board import plan_map, plans, views
from app.routers import board as router

MIGRATIONS = Path(__file__).parent.parent / "app" / "migrations"
OPS = [{"op": "put_stop", "stop": {"id": "a", "lane": "l", "title": "A"}}]
READ = {"slug": "p31", "version": 4, "map": {"lanes": [], "stops": [], "edges": [], "problems": []}}


def MapError(text, status=422):  # noqa: N802
    from app.board import plan_map

    return plan_map.MapError(text, status)


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(router.router, prefix="/board")
    return TestClient(app)


def body(**overrides):
    return {
        "ops": OPS,
        "author": "agent:claude",
        "reason": "add a stop",
        "expected_version": 3,
    } | overrides


def test_migration_055_adds_the_map_and_kind_columns_idempotently():
    [path] = MIGRATIONS.glob("055_*.sql")
    sql = re.sub(r"--[^\n]*", "", path.read_text(encoding="utf-8"))
    statements = [s.strip() for s in sql.split(";") if s.strip()]
    assert all(s.startswith("ALTER TABLE plan_versions") for s in statements)
    text = " ".join(" ".join(statements).split())
    assert text.count("ADD COLUMN") == text.count("ADD COLUMN IF NOT EXISTS") == 2
    assert "ADD COLUMN IF NOT EXISTS map JSONB" in text
    assert "ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'body'" in text
    assert "map JSONB NOT NULL" not in text


@pytest.mark.parametrize(
    ("status", "text"),
    [
        (404, "that plan is not on the board"),
        (409, "the map is out of date"),
        (422, "no stop 'ghost'"),
        (422, "no change"),
    ],
)
def test_a_patch_answers_with_the_map_errors_own_status_whatever_its_text(client, status, text):
    with patch.object(plans, "patch_map", AsyncMock(side_effect=MapError(text, status))):
        res = client.post("/board/plans/p31/map", json=body())
    assert res.status_code == status
    assert text in res.text


@pytest.mark.parametrize(
    ("status", "text"),
    [(404, "that plan is not on the board"), (404, "version 9 does not exist"), (422, "no stop")],
)
def test_a_map_read_answers_with_the_map_errors_own_status_whatever_its_text(client, status, text):
    with patch.object(plans, "get_map", AsyncMock(side_effect=MapError(text, status))):
        res = client.get("/board/plans/p31/map")
    assert res.status_code == status


def test_a_patch_passes_its_ops_author_reason_and_base_version_through(client):
    patch_map = AsyncMock(return_value=READ)
    with patch.object(plans, "patch_map", patch_map):
        res = client.post("/board/plans/p31/map", json=body())
    assert res.status_code in (200, 201)
    assert res.json() == READ
    patch_map.assert_awaited_once()
    args, kwargs = patch_map.await_args
    assert (args or [kwargs["slug"]])[0] == "p31"
    assert kwargs["ops"] == OPS
    assert kwargs["author"] == "agent:claude"
    assert kwargs["reason"] == "add a stop"
    assert kwargs["expected_version"] == 3


@pytest.mark.parametrize(
    "bad",
    [
        {"author": "somebody"},
        {"reason": "x"},
        {"expected_version": 0},
    ],
)
def test_a_malformed_patch_is_refused_before_it_reaches_the_plan(client, bad):
    patch_map = AsyncMock(return_value=READ)
    with patch.object(plans, "patch_map", patch_map):
        res = client.post("/board/plans/p31/map", json=body(**bad))
    assert res.status_code == 422
    patch_map.assert_not_awaited()


def test_a_patch_without_ops_or_author_is_refused(client):
    for missing in ("ops", "author", "reason"):
        payload = body()
        del payload[missing]
        assert client.post("/board/plans/p31/map", json=payload).status_code == 422


def test_a_map_read_asks_for_the_latest_or_the_given_version(client):
    get_map = AsyncMock(return_value=READ)
    with patch.object(plans, "get_map", get_map):
        assert client.get("/board/plans/p31/map").json() == READ
        assert client.get("/board/plans/p31/map?version=2").status_code == 200
    asked = [
        call.kwargs.get("version", call.args[1] if len(call.args) > 1 else None)
        for call in get_map.await_args_list
    ]
    assert asked == [None, 2]


def test_a_map_read_refuses_version_zero(client):
    with patch.object(plans, "get_map", AsyncMock(return_value=READ)):
        assert client.get("/board/plans/p31/map?version=0").status_code == 422


def test_the_plan_error_text_match_is_not_how_map_errors_get_their_status():
    """`no stop` starts with `no `, which _plan_error reads as 404; a MapError must stay 422."""
    assert router._plan_error(plans.PlanError("no stop 'x'")).status_code == 404
    assert MapError("no stop 'x'").status == 422


SAVED = {
    "lanes": [{"id": "l", "name": "Lane"}],
    "stops": [{"id": "a", "lane": "l", "title": "A"}],
    "edges": [],
}


@pytest.mark.parametrize("bad", ["\x00", "\ud800"], ids=["a NUL", "a lone surrogate"])
@pytest.mark.parametrize(
    ("fields", "place"),
    [
        (lambda bad: {"title": f"A{bad}"}, "stop 'a' title"),
        (lambda bad: {"meta": f"m{bad}"}, "a map"),
        (lambda bad: {f"k{bad}": 1}, "a map"),
    ],
    ids=["a title", "an extra value", "an extra key"],
)
def test_a_patch_with_text_postgres_cannot_hold_is_a_422_and_saves_nothing(
    client, fields, place, bad
):
    pool = MagicMock()
    pool.fetchrow = AsyncMock(return_value={"body": "", "map": json.dumps(SAVED)})
    row = AsyncMock(return_value={"id": uuid.UUID(int=1), "current_version": 3})
    ops = [{"op": "put_stop", "stop": {"id": "a"} | fields(bad)}]
    with patch.object(plans, "_map_row", row), patch.object(plans, "get_pool", lambda: pool):
        res = client.post(
            "/board/plans/p31/map",
            content=json.dumps(body(ops=ops)),
            headers={"content-type": "application/json"},
        )
    assert res.status_code == 422
    assert res.json()["detail"] == f"{place} can't hold a NUL or a lone surrogate"
    pool.acquire.assert_not_called()


PLAN = {"body": "text", "author": "agent:claude", "reason": "a reason"}


@pytest.fixture
def sazed(monkeypatch):
    """Send a body to the whole app, whose 422 this is about."""
    from app.config import settings
    from app.main import app

    monkeypatch.setattr(settings, "api_key", "")
    client = TestClient(app)
    headers = {"content-type": "application/json"}
    return lambda method, path, sent: client.request(
        method, path, content=json.dumps(sent), headers=headers
    )


@pytest.mark.parametrize(
    ("method", "path", "sent", "field"),
    [
        ("post", "/board/plans/p31/map", body(), "reason"),
        ("post", "/board/plans", PLAN | {"slug": "p99", "title": "A plan"}, "title"),
        ("post", "/board/plans", PLAN | {"slug": "p99", "title": "A plan"}, "body"),
        ("post", "/board/projects", {"slug": "garden", "title": "Garden"}, "title"),
        ("patch", "/board/projects/garden", {"latest_update": "moved"}, "latest_update"),
        ("post", "/board/projects/garden/workstreams", {"title": "Step"}, "title"),
    ],
)
@pytest.mark.parametrize("bad", ["\x00", "\ud800"], ids=["a NUL", "a lone surrogate"])
def test_text_postgres_cannot_hold_is_a_422_on_every_board_body(
    sazed, method, path, sent, field, bad
):
    res = sazed(method, path, sent | {field: f"{sent[field]}{bad}"})
    assert res.status_code == 422
    [error] = res.json()["detail"]
    assert error["loc"] == ["body", field]
    assert "input" not in error


@pytest.mark.parametrize("bad", ["\x00", "\ud800"], ids=["a NUL", "a lone surrogate"])
def test_text_postgres_cannot_hold_in_a_projects_repos_is_a_422(sazed, bad):
    res = sazed("patch", "/board/projects/garden", {"repos": ["a", f"b{bad}"]})
    assert res.status_code == 422


def _stop(n: int, cards: int) -> dict:
    return {
        "id": f"s{n}",
        "lane": "l",
        "title": "t" * 60,
        "sub": "s" * 80,
        "note": "n" * 300,
        "links": [f"item:{uuid.UUID(int=n * 100 + k)}" for k in range(cards)],
        "resolved": {
            "status": "in_flight",
            "progress": {"done": 1, "total": cards},
            "by_hand": False,
            "cards": [
                {"id": f"item:{uuid.UUID(int=n * 100 + k)}", "title": "c" * 300, "stage": "doing"}
                for k in range(cards)
            ],
        },
    }


def big_map(stops=80, cards=30) -> dict:
    return {
        "lanes": [{"id": "l", "name": "Lane", "sub": ""}],
        "stops": [_stop(n, cards) for n in range(stops)],
        "edges": [],
        "problems": [],
    }


def test_a_small_plan_with_a_map_comes_back_whole():
    small = {"slug": "p", "body": "hi", "sections": [], "map": big_map(stops=2, cards=1)}
    assert views.plan_view(small) == small


def test_a_large_map_is_bounded_before_it_reaches_a_model():
    plan = {"slug": "p31", "body": "hi", "sections": [], "map": big_map()}
    assert views.result_chars(plan) > views.RESULT_CHARS
    out = views.plan_view(views.jsonable(plan))
    assert views.result_chars(out) <= views.RESULT_CHARS
    assert "truncated" in out


def test_a_bounded_map_keeps_every_stop_its_status_and_a_count_of_the_cards_it_cut():
    plan = {"slug": "p31", "body": "hi", "sections": [], "map": big_map()}
    out = views.plan_view(views.jsonable(plan))["map"]
    assert [s["id"] for s in out["stops"]] == [f"s{n}" for n in range(80)]
    for stop in out["stops"]:
        r = stop["resolved"]
        assert r["status"] == "in_flight"
        assert r["progress"] == {"done": 1, "total": 30}
        assert set(r["cards"][0]) == {"id", "title", "stage"}
        assert len(r["cards"]) + r["cards_omitted"] == 30


def test_a_large_map_beside_a_large_plan_still_fits():
    plan = {
        "slug": "p31",
        "body": "word " * 40_000,
        "sections": [{"id": "a", "text": "word " * 40_000, "cards": []}],
        "map": big_map(stops=40),
    }
    out = views.plan_view(views.jsonable(plan))
    assert views.result_chars(out) <= views.RESULT_CHARS
    assert len(out["map"]["stops"]) == 40


def test_a_plan_without_a_map_is_bounded_as_before():
    plan = {"slug": "p", "body": "word " * 40_000, "sections": [], "map": None}
    out = views.plan_view(plan)
    assert views.result_chars(out) <= views.RESULT_CHARS
    assert out["map"] is None


PLAN_ID = "11111111-0000-0000-0000-000000000001"


def _resolved_plan(m: dict, card_title: int = 100, **plan) -> dict:
    assert plan_map.validate(m) is None
    cards = [
        {
            "id": link,
            "title": "c" * card_title,
            "stage": "doing",
            "plan_id": PLAN_ID,
            "plan_section": None,
        }
        for stop in m["stops"]
        for link in stop.get("links", [])
    ]
    resolved = plan_map.resolve(m, cards, [], PLAN_ID)
    return views.jsonable({"slug": "p31", "body": "hi", "sections": [], "map": resolved} | plan)


def heavy_map() -> dict:
    lane = "l" * 40
    ids = [f"{n:02d}" + "s" * 38 for n in range(80)]
    stops = [
        {
            "id": sid,
            "lane": lane,
            "title": ("é" * 10 + f"{n:02d}").ljust(60, "t"),
            "links": [f"item:{uuid.UUID(int=n + 1)}"],
        }
        for n, sid in enumerate(ids)
    ]
    pairs = itertools.islice(itertools.combinations(ids, 2), 120)
    edges = [{"from": a, "to": b, "label": "é" + "e" * 59} for a, b in pairs]
    return {"lanes": [{"id": lane, "name": "Lane", "sub": ""}], "stops": stops, "edges": edges}


def assert_bounded_whole_stops(out: dict, edges: int) -> None:
    assert views.result_chars(out) <= views.RESULT_CHARS
    shown = out["map"]
    assert [s["id"] for s in shown["stops"]] == [s["id"] for s in heavy_map()["stops"]][
        : len(shown["stops"])
    ]
    assert all(s["resolved"]["status"] == "in_flight" for s in shown["stops"])
    assert len(shown.get("edges", [])) + shown.get("edges_omitted", 0) == edges


def test_a_valid_map_of_80_stops_and_120_edges_with_accented_titles_stays_under_the_cap():
    plan = _resolved_plan(heavy_map())
    assert views.result_chars(plan) > views.RESULT_CHARS
    out = views.plan_view(plan)
    assert_bounded_whole_stops(out, 120)
    assert len(out["map"]["stops"]) == 80
    assert "truncated" in out


def test_a_valid_heavy_map_beside_a_large_body_still_fits_with_every_stop_and_status():
    plan = _resolved_plan(heavy_map(), body="word " * 40_000)
    out = views.plan_view(plan)
    assert_bounded_whole_stops(out, 120)
    assert len(out["map"]["stops"]) == 80


def test_edges_dropped_to_fit_are_counted_in_edges_omitted():
    plan = _resolved_plan(heavy_map(), body="word " * 40_000, sections=[{"id": "a", "cards": []}])
    out = views.plan_view(plan)
    assert views.result_chars(out) <= views.RESULT_CHARS
    shown = out["map"]
    assert shown.get("edges_omitted", 0) == 120 - len(shown.get("edges", []))
    assert all({"from", "to"} <= set(e) for e in shown.get("edges", []))


def extras_map() -> dict:
    m = heavy_map()
    m["stops"] = m["stops"][:40]
    for stop in m["stops"]:
        stop["data"] = "d" * 300
    m["edges"] = [
        e
        for e in m["edges"]
        if e["from"] in {s["id"] for s in m["stops"]} and e["to"] in {s["id"] for s in m["stops"]}
    ][:30]
    for edge in m["edges"]:
        edge["style"] = "z" * 100
    m["lanes"][0]["colour"] = "c" * 100
    m["theme"] = {"blob": "m" * 28_000}
    return m


def test_a_map_with_extra_fields_on_every_level_is_bounded_and_keeps_its_stops():
    plan = _resolved_plan(extras_map(), card_title=300)
    assert views.result_chars(plan) > views.RESULT_CHARS
    out = views.plan_view(plan)
    assert views.result_chars(out) <= views.RESULT_CHARS
    assert [s["id"] for s in out["map"]["stops"]] == [s["id"] for s in extras_map()["stops"]]
    assert all(s["resolved"]["status"] == "in_flight" for s in out["map"]["stops"])
    assert "truncated" in out


def test_a_small_map_with_extra_fields_comes_back_whole():
    m = {
        "lanes": [{"id": "l", "name": "L", "colour": "teal"}],
        "stops": [{"id": "a", "lane": "l", "title": "A", "pos": {"x": 1}}],
        "edges": [],
        "theme": "dark",
    }
    plan = _resolved_plan(m)
    assert views.plan_view(plan) == plan
