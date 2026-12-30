"""The `sessions` frame a computer sends on /devices/socket: what is kept and where it goes."""

import uuid
from datetime import UTC, datetime

import pytest

from app.devices import service

STARTED_MS = 1_798_600_000_000
STARTED = datetime.fromtimestamp(1_798_600_000, UTC)


def entry(session_id: str = "s1", **fields) -> dict:
    return {"id": session_id, "status": "busy"} | fields


def rows(*entries) -> list[dict]:
    return service.frame_sessions({"type": "sessions", "sessions": list(entries)})


def test_a_good_frame_gives_one_row_per_session():
    sent = entry(
        name="Trail map runner setup",
        status="waiting",
        waiting_for="permission prompt",
        started_at=STARTED_MS,
        cwd="/work/trail-map",
    )

    assert rows(sent) == [
        {
            "id": "s1",
            "name": "Trail map runner setup",
            "status": "waiting",
            "waiting_for": "permission prompt",
            "started_at": STARTED,
        }
    ]


def test_an_empty_list_is_a_frame_with_no_sessions():
    assert rows() == []


@pytest.mark.parametrize(
    "frame",
    [
        {"type": "state", "sessions": []},
        {"type": "sessions"},
        {"type": "sessions", "sessions": {"id": "s1"}},
        {"type": "sessions", "sessions": "s1"},
    ],
)
def test_anything_else_is_not_a_sessions_frame(frame):
    assert service.frame_sessions(frame) is None


@pytest.mark.parametrize(
    "bad",
    [
        "s2",
        None,
        {"status": "busy"},
        entry(""),
        entry("x" * 65),
        entry(7),
        {"id": "s2"},
        entry("s2", status="done"),
        entry("s2", status=["busy"]),
    ],
)
def test_a_bad_entry_is_dropped_and_the_rest_are_kept(bad):
    assert [r["id"] for r in rows(bad, entry("x" * 64))] == ["x" * 64]


def test_the_first_entry_wins_on_a_repeated_id():
    kept = rows(entry(status="idle"), entry(status="busy"))

    assert [(r["id"], r["status"]) for r in kept] == [("s1", "idle")]


def test_at_most_sixty_sessions_are_kept():
    kept = rows(*(entry(f"s{n}") for n in range(61)))

    assert [r["id"] for r in kept] == [f"s{n}" for n in range(60)]


@pytest.mark.parametrize(
    ("name", "kept"),
    [
        ("  Recipe app handoff \n", "Recipe app handoff"),
        ("x" * 201, "x" * 200),
        ("   ", None),
        (7, None),
        (None, None),
    ],
)
def test_name(name, kept):
    assert rows(entry(name=name))[0]["name"] == kept


@pytest.mark.parametrize(
    ("status", "waiting_for", "kept"),
    [
        ("waiting", "x" * 61, "x" * 60),
        ("waiting", 7, None),
        ("busy", "permission prompt", None),
        ("idle", "input needed", None),
    ],
)
def test_waiting_for(status, waiting_for, kept):
    assert rows(entry(status=status, waiting_for=waiting_for))[0]["waiting_for"] == kept


@pytest.mark.parametrize(
    "started_at",
    [None, True, str(STARTED_MS), 1e20, -1e20, float("nan"), float("inf")],
)
def test_a_start_time_that_is_not_a_moment_is_none(started_at):
    assert rows(entry(started_at=started_at))[0]["started_at"] is None


@pytest.mark.parametrize("stored", [True, False])
async def test_record_hands_the_rows_to_the_store_and_says_what_it_says(monkeypatch, stored):
    calls = []

    async def set_open_sessions(device_id, conn_id, found):
        calls.append((device_id, conn_id, found))
        return stored

    async def touch(device_id, conn_id):
        return True

    monkeypatch.setattr(service.store, "set_open_sessions", set_open_sessions, raising=False)
    monkeypatch.setattr(service.store, "touch", touch)
    device_id, conn_id = uuid.uuid4(), uuid.uuid4()

    result = await service.record(device_id, conn_id, {"type": "sessions", "sessions": []})

    assert calls == [(device_id, conn_id, [])]
    assert result is stored
