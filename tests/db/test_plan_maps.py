"""Plan maps on Postgres (plan 31 v3, S2): a map patch writes a version of kind `map` that copies
the body, and a body save carries the map forward. Runs where TEST_DATABASE_URL is set.

Interface under test: `plans.patch_map(slug, *, ops, author, reason, expected_version)` and
`plans.get_map(slug, version=None)` return `{"slug", "version", "map"}` with the map resolved;
`plan_map.MapError.status` is 404, 409 or 422.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI

from app.backlog import store as backlog
from app.board import events, plan_map, plans, projects
from app.board.plan_map import MapError
from app.routers import board as router

SLUG = "p31"
BODY = """# Plan: maps {#top}

Why this plan exists, in a few words that stay put across every edit below.

## Step one {#step-1}

Build the first part of the thing and test it against the real database.

## Step two {#step-2}

Build the second part once the first part has landed on main.

## Step three {#step-3}

Wire both parts together and write the docs for whoever picks it up next.
"""

MAP = {
    "lanes": [{"id": "main", "name": "Main", "sub": ""}],
    "stops": [
        {"id": "one", "lane": "main", "title": "One", "links": ["section:step-1"]},
        {"id": "two", "lane": "main", "title": "Two", "status": "next"},
    ],
    "edges": [{"from": "one", "to": "two"}],
}
PUT = [{"op": "put_map", "map": MAP}]

_CLEAR = (
    "DELETE FROM card_events",
    "DELETE FROM agent_session_events",
    "DELETE FROM agent_sessions",
    "DELETE FROM pr_snapshots",
    "DELETE FROM backlog_items",
    "DELETE FROM jobs",
    "DELETE FROM plans",
    "DELETE FROM projects",
)


@pytest.fixture
async def db(pool):
    for statement in _CLEAR:
        await pool.execute(statement)
    return pool


async def _insert(pool, table: str, **cols) -> uuid.UUID:
    marks = ", ".join(f"${i}" for i in range(1, len(cols) + 1))
    return await pool.fetchval(
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({marks}) RETURNING id", *cols.values()
    )


async def _card(pool, status="new", **cols) -> uuid.UUID:
    base = {
        "type": "planned",
        "status": status,
        "title": "A card",
        "fingerprint": "a card",
        "source": "console",
    }
    return await _insert(pool, "backlog_items", **(base | cols))


async def make(**kw):
    return await plans.create(
        slug=SLUG, title="Maps", body=BODY, author="pryce", reason="first draft", **kw
    )


async def patch(ops=PUT, expected=None, reason="map edit", slug=SLUG):
    return await plans.patch_map(
        slug, ops=ops, author="agent:claude", reason=reason, expected_version=expected
    )


def doc(raw):
    return json.loads(raw) if isinstance(raw, str) else raw


async def stored(db, slug=SLUG):
    rows = await db.fetch(
        "SELECT v.version, v.kind, v.body, v.map, v.author, v.reason FROM plan_versions v"
        " JOIN plans p ON p.id = v.plan_id WHERE p.slug = $1 ORDER BY v.version",
        slug,
    )
    return [dict(r) | {"map": doc(r["map"])} for r in rows]


def stop_status(read, stop_id: str) -> str:
    return next(s for s in read["map"]["stops"] if s["id"] == stop_id)["resolved"]["status"]


async def test_plan_versions_gain_a_nullable_map_and_a_kind_that_defaults_to_body(db):
    cols = {
        r["column_name"]: r
        for r in await db.fetch(
            "SELECT column_name, data_type, is_nullable, column_default FROM"
            " information_schema.columns WHERE table_name = 'plan_versions'"
        )
    }
    assert (cols["map"]["data_type"], cols["map"]["is_nullable"]) == ("jsonb", "YES")
    assert (cols["kind"]["data_type"], cols["kind"]["is_nullable"]) == ("text", "NO")
    assert "'body'" in cols["kind"]["column_default"]


async def test_a_new_plan_has_a_body_version_and_no_map(db):
    await make()
    [v1] = await stored(db)
    assert (v1["kind"], v1["map"]) == ("body", None)


async def test_a_patch_writes_a_map_version_with_a_byte_identical_body(db):
    await make()
    out = await patch(expected=1)
    v1, v2 = await stored(db)
    assert (v2["version"], v2["kind"]) == (2, "map")
    assert v2["body"].encode() == v1["body"].encode() == BODY.encode()
    assert v2["map"] == MAP
    assert (v2["author"], v2["reason"]) == ("agent:claude", "map edit")
    assert v1["map"] is None
    assert await db.fetchval("SELECT current_version FROM plans WHERE slug = $1", SLUG) == 2
    assert out["version"] == 2
    assert out["map"]["stops"][0]["id"] == "one"


async def test_a_second_patch_merges_onto_the_current_map_and_keeps_the_body(db):
    await make()
    await patch(expected=1)
    await patch(
        [{"op": "put_stop", "stop": {"id": "two", "title": "Second"}}], expected=2, reason="retitle"
    )
    v1, _, v3 = await stored(db)
    assert (v3["version"], v3["kind"]) == (3, "map")
    assert v3["body"] == v1["body"]
    assert [s["title"] for s in v3["map"]["stops"]] == ["One", "Second"]
    assert v3["map"]["stops"][1]["status"] == "next"


async def test_a_patch_without_a_base_version_still_writes(db):
    await make()
    assert (await patch())["version"] == 2


async def test_a_patch_leaves_a_linked_cards_approval_unchanged_but_a_body_edit_changes_it(db):
    await make()
    pid = await plans.plan_id(SLUG)
    card = await _card(
        db,
        plan_id=pid,
        plan_section="step-1",
        plan_version=1,
        plan_approved_at=datetime.now(UTC),
        plan_approved_by="pryce",
        plan_approved_plan_id=pid,
        plan_approved_section="step-1",
        plan_approved_version=1,
    )
    assert (await events.state(card))["plan_changed"] is False

    await patch(expected=1)
    assert (await events.state(card))["plan_changed"] is False

    await plans.save(
        SLUG,
        body=BODY.replace("Build the first part", "Rebuild the first part"),
        author="pryce",
        reason="edit step one",
        expected_version=2,
    )
    assert (await events.state(card))["plan_changed"] is True


async def test_a_body_save_carries_the_map_forward_and_writes_kind_body(db):
    await make()
    await patch(expected=1)
    await plans.save(
        SLUG,
        body=BODY.replace("Wire both parts", "Wire the parts"),
        author="pryce",
        reason="tweak",
        expected_version=2,
    )
    *_, v3 = await stored(db)
    assert (v3["version"], v3["kind"]) == (3, "body")
    assert v3["map"] == MAP
    assert "Wire the parts" in v3["body"]


async def test_a_save_on_a_plan_with_no_map_leaves_the_map_null(db):
    await make()
    await plans.save(
        SLUG,
        body=BODY.replace("Wire both parts", "Wire the parts"),
        author="pryce",
        reason="tweak",
    )
    assert [(v["kind"], v["map"]) for v in await stored(db)] == [("body", None), ("body", None)]


async def test_a_stale_base_version_gets_409_and_writes_nothing(db):
    await make()
    await patch(expected=1)
    with pytest.raises(MapError) as caught:
        await patch(
            [{"op": "put_stop", "stop": {"id": "two", "title": "Late"}}], expected=1, reason="late"
        )
    assert caught.value.status == 409
    assert len(await stored(db)) == 2


async def test_a_patch_makes_a_concurrent_body_save_read_again(db):
    await make()
    await patch(expected=1)
    with pytest.raises(plans.PlanError, match="moved to"):
        await plans.save(
            SLUG,
            body=BODY.replace("Wire both parts", "Wire the parts"),
            author="pryce",
            reason="tweak",
            expected_version=1,
        )


async def test_a_patch_that_changes_nothing_gets_422_and_writes_nothing(db):
    await make()
    await patch(expected=1)
    with pytest.raises(MapError) as caught:
        await patch(PUT, expected=2, reason="again")
    assert caught.value.status == 422
    assert len(await stored(db)) == 2


async def test_removing_over_half_the_stops_without_rewrite_gets_422_and_writes_nothing(db):
    await make()
    await patch(expected=1)
    with pytest.raises(MapError) as caught:
        await patch([{"op": "remove", "id": "two"}, {"op": "remove", "id": "one"}], expected=2)
    assert caught.value.status == 422
    assert len(await stored(db)) == 2


async def test_an_unknown_plan_gets_404_from_a_patch_and_a_read(db):
    with pytest.raises(MapError) as caught:
        await patch(slug="ghost")
    assert caught.value.status == 404
    with pytest.raises(MapError) as caught:
        await plans.get_map("ghost")
    assert caught.value.status == 404


async def test_a_link_to_a_card_that_does_not_exist_gets_422(db):
    await make()
    bad = {
        **MAP,
        "stops": [{"id": "one", "lane": "main", "title": "One", "links": [f"item:{uuid.uuid4()}"]}],
        "edges": [],
    }
    with pytest.raises(MapError) as caught:
        await patch([{"op": "put_map", "map": bad}])
    assert caught.value.status == 422
    assert len(await stored(db)) == 1


async def test_a_link_to_a_section_the_plan_does_not_have_gets_422(db):
    await make()
    bad = {
        **MAP,
        "stops": [{"id": "one", "lane": "main", "title": "One", "links": ["section:nowhere"]}],
        "edges": [],
    }
    with pytest.raises(MapError) as caught:
        await patch([{"op": "put_map", "map": bad}])
    assert caught.value.status == 422
    assert len(await stored(db)) == 1


async def test_a_stop_reads_the_stage_of_the_card_it_links(db):
    await make()
    card = await _card(db, "new")
    stop = {"id": "one", "lane": "main", "title": "One", "links": [f"item:{card}"]}
    await patch([{"op": "put_map", "map": {**MAP, "stops": [stop], "edges": []}}])
    assert stop_status(await plans.get_map(SLUG), "one") == "planned"
    await db.execute("UPDATE backlog_items SET status = 'done' WHERE id = $1", card)
    assert stop_status(await plans.get_map(SLUG), "one") == "done"


async def test_a_dismissed_card_reads_dropped_and_a_parked_one_planned(db):
    await make()
    gone, parked = await _card(db, "dismissed"), await _card(db, "parked")
    stops = [
        {"id": "gone", "lane": "main", "title": "G", "links": [f"item:{gone}"]},
        {"id": "held", "lane": "main", "title": "H", "links": [f"item:{parked}"]},
    ]
    await patch([{"op": "put_map", "map": {**MAP, "stops": stops, "edges": []}}])
    read = await plans.get_map(SLUG)
    assert (stop_status(read, "gone"), stop_status(read, "held")) == ("dropped", "planned")
    assert read["map"]["problems"] == []


async def test_a_card_that_vanishes_after_the_patch_becomes_a_problem(db):
    await make()
    card = await _card(db, "shortlisted")
    stop = {"id": "one", "lane": "main", "title": "One", "links": [f"item:{card}"]}
    await patch([{"op": "put_map", "map": {**MAP, "stops": [stop], "edges": []}}])
    await db.execute("DELETE FROM backlog_items WHERE id = $1", card)
    read = await plans.get_map(SLUG)
    assert read["map"]["problems"] == [{"stop": "one", "link": f"item:{card}"}]


async def test_a_section_cards_status_comes_from_cards_filed_against_it(db):
    await make()
    pid = await plans.plan_id(SLUG)
    await patch(expected=1)
    assert stop_status(await plans.get_map(SLUG), "one") == "planned"
    await _card(db, "new", plan_id=pid, plan_section="step-1", plan_version=1)
    await _card(db, "done", plan_id=pid, plan_section="step-1", plan_version=1)
    read = await plans.get_map(SLUG)
    stop = next(s for s in read["map"]["stops"] if s["id"] == "one")
    assert stop["resolved"]["progress"]["total"] == 2
    assert stop["resolved"]["progress"]["done"] == 1


async def test_a_later_save_that_removes_a_section_leaves_a_problem_on_its_stop(db):
    await make()
    stop = {"id": "one", "lane": "main", "title": "One", "links": ["section:step-3"]}
    await patch([{"op": "put_map", "map": {**MAP, "stops": [stop], "edges": []}}], expected=1)
    await plans.save(
        SLUG,
        body=BODY.split("## Step three")[0],
        author="pryce",
        reason="drop step three",
        expected_version=2,
    )
    read = await plans.get_map(SLUG)
    assert read["map"]["problems"] == [{"stop": "one", "link": "section:step-3"}]


async def test_get_map_reads_a_version_and_defaults_to_the_latest(db):
    await make()
    await patch(expected=1)
    await plans.save(
        SLUG,
        body=BODY.replace("Wire both parts", "Wire the parts"),
        author="pryce",
        reason="tweak",
        expected_version=2,
    )
    assert (await plans.get_map(SLUG, 1)) == {"slug": SLUG, "version": 1, "map": None}
    assert (await plans.get_map(SLUG, 2))["map"]["stops"][0]["id"] == "one"
    latest = await plans.get_map(SLUG)
    assert latest["version"] == 3
    assert latest["map"]["stops"][0]["id"] == "one"
    with pytest.raises(MapError) as caught:
        await plans.get_map(SLUG, 9)
    assert caught.value.status == 404


async def test_a_card_closed_by_a_merged_pr_turns_its_stop_done_with_no_new_version(db):
    await make()
    card = await _card(db, "new", pr_repo="Owner/Repo", pr_number=7)
    stop = {"id": "one", "lane": "main", "title": "One", "links": [f"item:{card}"]}
    await patch([{"op": "put_map", "map": {**MAP, "stops": [stop], "edges": []}}], expected=1)
    assert stop_status(await plans.get_map(SLUG), "one") == "in_flight"
    versions_before = await stored(db)

    await backlog.close_for_merged_pr("owner/repo", 7)

    assert stop_status(await plans.get_map(SLUG), "one") == "done"
    assert await stored(db) == versions_before


async def test_a_patch_is_not_plan_activity_for_the_stale_clock_or_the_projects_tier(db):
    now = datetime.now(UTC).replace(microsecond=0)
    saved = now - timedelta(days=30)
    await _insert(db, "projects", slug="clock", title="Clock", created_at=now - timedelta(days=60))
    await make(project="clock", state="active")
    pid = await plans.plan_id(SLUG)
    await db.execute("UPDATE plan_versions SET created_at = $1 WHERE plan_id = $2", saved, pid)
    await _card(db, plan_id=pid, plan_section="step-1", plan_version=1, updated_at=now)

    before = await plans.get_plan(SLUG)
    assert before["has_map"] is False
    tier_before = (await projects.get_project("clock"))["tier"]
    assert (before["stale"], before["last_saved_at"]) == (True, saved)
    assert tier_before == "parked"

    await patch(expected=1)

    after = await plans.get_plan(SLUG)
    assert after["version"] == 2
    assert after["last_saved_at"] == saved
    assert after["stale"] is True
    assert after["cards_moved_since"] == before["cards_moved_since"] == 1
    project = await projects.get_project("clock")
    assert (project["tier"], project["last_activity_at"]) == ("parked", saved)
    [listed] = await plans.list_plans("clock")
    assert listed["last_saved_at"] == saved
    assert listed["has_map"] is True


async def test_a_body_save_after_a_patch_is_activity_again(db):
    now = datetime.now(UTC).replace(microsecond=0)
    await _insert(db, "projects", slug="clock", title="Clock", created_at=now - timedelta(days=60))
    await make(project="clock", state="active")
    pid = await plans.plan_id(SLUG)
    await db.execute(
        "UPDATE plan_versions SET created_at = $1 WHERE plan_id = $2", now - timedelta(days=30), pid
    )
    await patch(expected=1)
    assert (await projects.get_project("clock"))["tier"] == "parked"
    await plans.save(
        SLUG,
        body=BODY.replace("Wire both parts", "Wire the parts"),
        author="pryce",
        reason="tweak",
        expected_version=2,
    )
    assert (await projects.get_project("clock"))["tier"] == "active"


async def test_filing_and_saving_never_resolve_a_map(db, monkeypatch):
    await make()
    await patch(expected=1)

    def boom(*args, **kwargs):
        raise AssertionError("get_plan, save, create and update must not resolve the map")

    monkeypatch.setattr(plan_map, "resolve", boom)
    with pytest.raises(AssertionError, match="must not resolve"):
        await plans.get_map(SLUG)

    created = await plans.create(
        slug="other", title="Other", body=BODY, author="pryce", reason="first draft"
    )
    saved = await plans.save(
        SLUG,
        body=BODY.replace("Wire both parts", "Wire the parts"),
        author="pryce",
        reason="tweak",
        expected_version=2,
    )
    updated = await plans.update(SLUG, title="Maps again")
    got = await plans.get_plan(SLUG)
    await plans.list_plans()
    for result in (created, saved, updated, got):
        assert "map" not in result
    assert got["version"] == 3


@pytest.mark.parametrize(
    ("raw", "status"), [("dismissed", "dropped"), ("stale", "dropped"), ("parked", "planned")]
)
async def test_a_section_whose_only_card_is_off_the_board_reads_that_cards_status(db, raw, status):
    await make()
    pid = await plans.plan_id(SLUG)
    await _card(db, raw, plan_id=pid, plan_section="step-1", plan_version=1)
    await patch(expected=1)
    for read in (await plans.get_map(SLUG), await plans.read_plan(SLUG)):
        stop = next(s for s in read["map"]["stops"] if s["id"] == "one")
        assert (stop["resolved"]["status"], stop["resolved"]["by_hand"]) == (status, False)
        assert "no cards yet" not in json.dumps(stop["resolved"])


async def test_a_section_with_one_live_card_and_one_dismissed_counts_only_the_live_one(db):
    await make()
    pid = await plans.plan_id(SLUG)
    await _card(db, "new", plan_id=pid, plan_section="step-1", plan_version=1)
    await _card(db, "dismissed", plan_id=pid, plan_section="step-1", plan_version=1)
    await patch(expected=1)
    stop = next(s for s in (await plans.get_map(SLUG))["map"]["stops"] if s["id"] == "one")
    assert stop["resolved"]["progress"] == {"done": 0, "total": 1}
    assert stop["resolved"]["status"] == "planned"


EXTRAS = {
    "lanes": [{"id": "main", "name": "Main", "sub": "", "colour": "teal"}],
    "stops": [
        {"id": "one", "lane": "main", "title": "One", "links": ["section:step-1"], "pos": {"x": 1}},
        {"id": "two", "lane": "main", "title": "Two", "status": "next", "tags": ["a"]},
    ],
    "edges": [{"from": "one", "to": "two", "style": "dashed"}],
    "theme": {"dark": True},
}


async def test_extra_fields_are_stored_as_written_read_back_resolved_and_carried_by_a_body_save(db):
    await make()
    await patch([{"op": "put_map", "map": EXTRAS}], expected=1)
    [_, v2] = await stored(db)
    assert v2["map"] == EXTRAS
    read = (await plans.get_map(SLUG))["map"]
    assert read["theme"] == {"dark": True}
    assert read["lanes"] == EXTRAS["lanes"]
    assert read["edges"] == EXTRAS["edges"]
    assert [(s.get("pos"), s.get("tags")) for s in read["stops"]] == [
        ({"x": 1}, None),
        (None, ["a"]),
    ]
    await plans.save(
        SLUG,
        body=BODY.replace("Wire both parts", "Wire the parts"),
        author="pryce",
        reason="tweak",
        expected_version=2,
    )
    *_, v3 = await stored(db)
    assert v3["map"] == EXTRAS


async def test_a_stored_map_never_holds_resolved_or_problems(db):
    await make()
    await patch(expected=1)
    read = (await plans.get_map(SLUG))["map"]
    with pytest.raises(MapError) as caught:
        await patch([{"op": "put_map", "map": read}], expected=2, reason="rewrite: echo the read")
    assert caught.value.status == 422
    [*_, last] = await stored(db)
    assert "problems" not in last["map"]
    assert all("resolved" not in stop for stop in last["map"]["stops"])


@pytest.fixture
async def http():
    app = FastAPI()
    app.include_router(router.router, prefix="/board")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


def payload(ops=PUT, **overrides):
    return {"ops": ops, "author": "agent:claude", "reason": "map edit"} | overrides


async def test_the_plan_read_route_carries_the_map_resolved_or_null(db, http):
    await make()
    body = (await http.get(f"/board/plans/{SLUG}")).json()
    assert body["map"] is None
    await patch(expected=1)
    body = (await http.get(f"/board/plans/{SLUG}")).json()
    assert body["map"]["stops"][1]["resolved"]["status"] == "next"
    assert body["map"]["stops"][1]["resolved"]["by_hand"] is True
    assert body["map"]["problems"] == []
    assert body["body"] == BODY


async def test_the_map_read_route_returns_the_resolved_map_at_a_version(db, http):
    await make()
    await patch(expected=1)
    latest = (await http.get(f"/board/plans/{SLUG}/map")).json()
    assert (latest["slug"], latest["version"]) == (SLUG, 2)
    assert latest["map"]["stops"][0]["resolved"]["status"] == "planned"
    first = (await http.get(f"/board/plans/{SLUG}/map?version=1")).json()
    assert (first["version"], first["map"]) == (1, None)
    assert (await http.get(f"/board/plans/{SLUG}/map?version=9")).status_code == 404
    assert (await http.get("/board/plans/ghost/map")).status_code == 404


async def test_the_patch_route_writes_a_version_and_answers_with_each_errors_status(db, http):
    await make()
    ok = await http.post(f"/board/plans/{SLUG}/map", json=payload(expected_version=1))
    assert ok.status_code in (200, 201)
    assert ok.json()["version"] == 2

    retitle = [{"op": "put_stop", "stop": {"id": "two", "title": "Late"}}]
    stale = await http.post(f"/board/plans/{SLUG}/map", json=payload(retitle, expected_version=1))
    assert stale.status_code == 409

    nothing = await http.post(f"/board/plans/{SLUG}/map", json=payload(expected_version=2))
    assert nothing.status_code == 422

    ghost_stop = [{"op": "put_edge", "edge": {"from": "one", "to": "ghost"}}]
    missing = await http.post(f"/board/plans/{SLUG}/map", json=payload(ghost_stop))
    assert missing.status_code == 422
    assert "no stop" in missing.text

    unknown = await http.post("/board/plans/ghost/map", json=payload())
    assert unknown.status_code == 404
    assert len(await stored(db)) == 2


async def test_a_body_save_over_the_route_after_a_patch_with_a_stale_base_is_409(db, http):
    await make()
    await http.post(f"/board/plans/{SLUG}/map", json=payload(expected_version=1))
    res = await http.post(
        f"/board/plans/{SLUG}/versions",
        json={
            "body": BODY.replace("Wire both parts", "Wire the parts"),
            "author": "pryce",
            "reason": "tweak",
            "expected_version": 1,
        },
    )
    assert res.status_code == 409
