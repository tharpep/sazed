"""Device commands: sends, the claim on welcome and wake, result frames, the phone fallback."""

import asyncio
import json
import uuid
from datetime import timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import notices
from app.devices import live, service, store
from app.devices import tools as device_tools
from app.routers import devices as router
from tests.test_devices import HELLO, NOW, FakeStore, _auth


class FakeCommandStore(FakeStore):
    """FakeStore plus device_commands, with the owner and status rules of store.py."""

    def __init__(self) -> None:
        super().__init__()
        self.commands: dict[uuid.UUID, dict[str, Any]] = {}
        self.on_insert: Any = None

    def add(self, name: str = "Desk", approved: bool = True, **fields: Any) -> dict[str, Any]:
        return super().add(name, approved, **({"actions": ["notify", "receive"]} | fields))

    def add_command(
        self, device_id: uuid.UUID, status: str = "pending", ttl_s: int = 3600, **fields: Any
    ) -> dict[str, Any]:
        row = {
            "id": uuid.uuid4(),
            "device_id": device_id,
            "action": "receive",
            "args": {"url": "https://example.com"},
            "status": status,
            "requested_by": "api",
            "fallback": None,
            "result": None,
            "created_at": len(self.commands),
            "expires_at": NOW + timedelta(seconds=ttl_s),
            "sent_at": None,
            "done_at": None,
        } | fields
        self.commands[row["id"]] = row
        return row

    async def get(self, device_id: uuid.UUID) -> dict[str, Any] | None:
        row = self.rows.get(device_id)
        return self._out(row) if row else None

    async def insert_command(
        self,
        device_id: uuid.UUID,
        action: str,
        args: dict[str, Any],
        requested_by: str,
        ttl_s: int,
        to_phone: bool = False,
    ) -> dict[str, Any]:
        row = self.add_command(
            device_id,
            "expired" if to_phone else "pending",
            ttl_s,
            action=action,
            args=args,
            requested_by=requested_by,
            fallback="pushover" if to_phone else None,
        )
        if self.on_insert:
            self.on_insert(row)
        return {"id": row["id"], "status": row["status"]}

    async def requeue_receives(self, device_id: uuid.UUID, conn_id: uuid.UUID) -> None:
        if self._mine(device_id, conn_id) is None:
            return
        for c in self.commands.values():
            if (c["device_id"], c["action"], c["status"]) == (device_id, "receive", "sent"):
                if c["expires_at"] > NOW:
                    c["status"], c["sent_at"] = "pending", None

    async def claim(self, device_id: uuid.UUID, conn_id: uuid.UUID) -> list[dict[str, Any]]:
        mine = [c for c in self.commands.values() if c["device_id"] == device_id]
        for c in mine:
            if c["status"] == "pending" and c["expires_at"] <= NOW:
                c["status"] = "expired"
        if self._mine(device_id, conn_id) is None:
            return []
        claimed = sorted(
            (c for c in mine if c["status"] == "pending"), key=lambda c: c["created_at"]
        )
        for c in claimed:
            c["status"], c["sent_at"] = "sent", NOW
        return [{k: c[k] for k in ("id", "action", "args", "expires_at")} for c in claimed]

    async def finish(
        self,
        device_id: uuid.UUID,
        conn_id: uuid.UUID,
        command_id: uuid.UUID,
        ok: bool,
        error: str | None,
    ) -> bool:
        c = self.commands.get(command_id)
        if c is None or c["device_id"] != device_id or c["status"] != "sent":
            return False
        if self._mine(device_id, conn_id) is None:
            return False
        c |= {"status": "done" if ok else "failed", "done_at": NOW}
        c["result"] = {"ok": ok, "error": error}
        return True

    async def command_status(self, command_id: uuid.UUID) -> str | None:
        c = self.commands.get(command_id)
        return c["status"] if c else None

    async def expire_for_fallback(self, command_id: uuid.UUID) -> bool:
        c = self.commands[command_id]
        if c["status"] == "done":
            return False
        c |= {"status": "expired", "fallback": "pushover"}
        return True


STORE_NAMES = (
    "insert",
    "list_all",
    "approve",
    "by_token_hash",
    "hello",
    "touch",
    "set_state",
    "release",
    "get",
    "insert_command",
    "claim",
    "requeue_receives",
    "finish",
    "command_status",
    "expire_for_fallback",
)


@pytest.fixture
def fake(monkeypatch) -> FakeCommandStore:
    db = FakeCommandStore()
    for name in STORE_NAMES:
        monkeypatch.setattr(store, name, getattr(db, name))
    return db


@pytest.fixture
def pushes(monkeypatch) -> list[tuple]:
    sent: list[tuple] = []

    async def notify(kind, title, body, refs=None, url=None):
        sent.append((kind, title, body, url))
        return True

    monkeypatch.setattr(notices, "notify_simple", notify)
    return sent


@pytest.fixture
def client(fake) -> TestClient:
    app = FastAPI()
    app.include_router(router.token_router, prefix="/devices")
    app.include_router(router.router, prefix="/devices")
    return TestClient(app)


def _online(fake: FakeCommandStore, name: str = "Desk", **fields: Any) -> dict[str, Any]:
    return fake.add(name, **({"conn_id": uuid.uuid4(), "last_seen_at": NOW} | fields))


def _frames_until_closed(ws: Any) -> tuple[list[dict[str, Any]], int]:
    frames = []
    with pytest.raises(WebSocketDisconnect) as closed:
        while True:
            frames.append(ws.receive_json())
    return frames, closed.value.code


@pytest.mark.parametrize(
    "body",
    [
        {"kind": "link"},
        {"kind": "text"},
        {"kind": "notify", "text": "hi"},
        {"kind": "notify", "title": "hi"},
        {"kind": "link", "url": "javascript:alert(1)"},
        {"kind": "link", "url": "file:///etc/passwd"},
        {"kind": "link", "url": "https://"},
        {"kind": "link", "url": "ftp://example.com/x"},
        {"kind": "notify", "title": "t", "text": "b", "url": "javascript:alert(1)"},
        {"kind": "link", "url": "https://example.com/" + "a" * 2029},
        {"kind": "text", "text": "x" * 4001},
        {"kind": "text", "text": "x", "title": "t" * 121},
        {"kind": "page", "url": "https://example.com"},
        {"kind": "link", "url": "http://[::1"},
        {"kind": "link", "url": "https://example.com", "text": "also this"},
        {"kind": "text", "text": "hi", "url": "https://example.com"},
        {"kind": "text", "text": 5},
        {"kind": ["link"], "url": "https://example.com"},
    ],
)
def test_send_rejects_bad_bodies_with_422(client, fake, body):
    row = fake.add()
    assert client.post(f"/devices/{row['id']}/send", json=body).status_code == 422
    assert fake.commands == {}


@pytest.mark.parametrize(
    ("kind", "url", "text", "title"),
    [
        ("link", "javascript:alert(1)", None, None),
        ("link", "file:///etc/passwd", None, None),
        ("link", "data:text/html,hi", None, None),
        ("notify", None, "body", None),
        ("text", None, None, "title"),
        ("link", "http://[::1", None, None),
        ("link", "https://[bad]/x", None, None),
        ("link", "https://example.com", "and text", None),
        ("text", "https://example.com", "hi", None),
        ("link", ["https://example.com"], None, None),
        ("text", None, {"t": 1}, None),
        ("notify", None, "body", 7),
        (None, None, "hi", None),
        (["text"], None, "hi", None),
    ],
)
def test_send_problem_names_the_rule(kind, url, text, title):
    assert service.send_problem(kind, url, text, title) is not None


@pytest.mark.parametrize(
    ("kind", "url", "text", "title"),
    [
        ("link", "https://example.com/a?b=c", None, None),
        ("link", "HTTP://example.com", None, "Read this"),
        ("text", None, "x" * 4000, None),
        ("notify", None, "body", "t" * 120),
        ("notify", "https://example.com/" + "a" * 2028, "body", "title"),
    ],
)
def test_send_problem_accepts_good_sends(kind, url, text, title):
    assert service.send_problem(kind, url, text, title) is None


def test_send_unknown_device_is_404(client, fake):
    resp = client.post(f"/devices/{uuid.uuid4()}/send", json={"kind": "text", "text": "hi"})
    assert resp.status_code == 404


def test_send_to_an_unapproved_device_is_409(client, fake):
    row = fake.add(approved=False)
    resp = client.post(f"/devices/{row['id']}/send", json={"kind": "text", "text": "hi"})
    assert resp.status_code == 409
    assert fake.commands == {}


@pytest.mark.parametrize("field", ["text", "title", "source"])
def test_a_send_with_a_nul_is_a_422_and_queues_nothing(client, fake, field):
    row = fake.add()
    body = {"kind": "text", "text": "hi", field: "h\x00i"}
    assert client.post(f"/devices/{row['id']}/send", json=body).status_code == 422
    assert fake.commands == {}


def test_link_and_text_queue_a_receive_for_24_hours(client, fake):
    row = fake.add()
    link = client.post(
        f"/devices/{row['id']}/send",
        json={"kind": "link", "url": "https://example.com", "title": "Read"},
    ).json()
    text = client.post(
        f"/devices/{row['id']}/send", json={"kind": "text", "text": "hi", "source": "mcp"}
    ).json()
    assert set(link) == {"id", "status", "device_online"}
    assert link["status"] == "pending" and link["device_online"] is False
    stored = [fake.commands[uuid.UUID(r["id"])] for r in (link, text)]
    assert [c["action"] for c in stored] == ["receive", "receive"]
    assert stored[0]["args"] == {"url": "https://example.com", "title": "Read"}
    assert stored[1]["args"] == {"text": "hi"}
    assert [c["requested_by"] for c in stored] == ["api", "mcp"]
    assert all(c["expires_at"] == NOW + timedelta(hours=24) for c in stored)


def test_main_mounts_send_behind_the_api_key(monkeypatch):
    from app.config import settings
    from app.main import app

    monkeypatch.setattr(settings, "api_key", "secret")
    assert "post" in app.openapi()["paths"]["/devices/{device_id}/send"]
    resp = TestClient(app).post(f"/devices/{uuid.uuid4()}/send", json={"kind": "text"})
    assert resp.status_code == 401


@pytest.mark.parametrize(
    ("actions", "body"),
    [
        (["notify"], {"kind": "link", "url": "https://example.com"}),
        (["receive", "lock"], {"kind": "notify", "title": "t", "text": "b"}),
        ([], {"kind": "text", "text": "hi"}),
    ],
)
def test_send_to_a_device_that_does_not_take_the_action_is_409(client, fake, actions, body):
    row = fake.add(actions=actions)
    resp = client.post(f"/devices/{row['id']}/send", json=body)
    assert resp.status_code == 409
    assert fake.commands == {}


def test_hello_requeues_unanswered_receives_but_never_a_notify(client, fake):
    row = fake.add()
    lost = fake.add_command(row["id"], status="sent")
    shown = fake.add_command(
        row["id"], status="sent", action="notify", args={"title": "t", "body": "b"}
    )
    stale = fake.add_command(row["id"], status="sent", ttl_s=-1)
    with client.websocket_connect("/devices/socket", headers=_auth(row)) as ws:
        ws.send_json(HELLO)
        ws.receive_json()
        frame = ws.receive_json()
    assert frame["type"] == "invoke" and frame["id"] == str(lost["id"])
    assert fake.commands[lost["id"]]["status"] == "sent"
    assert fake.commands[shown["id"]]["status"] == "sent"
    assert fake.commands[stale["id"]]["status"] == "sent"


async def test_requeue_sql_holds_the_ownership_and_receive_rules(monkeypatch):
    seen: list[str] = []

    class Pool:
        async def execute(self, sql: str, *args: Any) -> str:
            seen.append(" ".join(sql.split()))
            return "UPDATE 0"

    monkeypatch.setattr(store, "get_pool", lambda: Pool())
    await store.requeue_receives(uuid.uuid4(), uuid.uuid4())
    assert "WHERE id = $1 AND conn_id = $2" in seen[0]
    assert "c.action = 'receive'" in seen[0] and "c.status = 'sent'" in seen[0]
    assert "c.expires_at > NOW()" in seen[0]


def test_every_ping_tick_claims_too(client, fake, monkeypatch):
    monkeypatch.setattr(service, "DEVICE_PING_S", 0.05)
    row = fake.add()
    with client.websocket_connect("/devices/socket", headers=_auth(row)) as ws:
        ws.send_json(HELLO)
        ws.receive_json()
        command = fake.add_command(row["id"])
        frames = []
        while not any(f["type"] == "invoke" for f in frames):
            frames.append(ws.receive_json())
            ws.send_json({"type": "pong"})
    assert frames[-1]["id"] == str(command["id"])
    assert {"type": "ping"} in frames


def test_welcome_sends_pending_rows_oldest_first_and_skips_expired(client, fake):
    row = fake.add()
    first = fake.add_command(row["id"], args={"url": "https://a.example"})
    late = fake.add_command(row["id"], ttl_s=-1)
    second = fake.add_command(row["id"], action="notify", args={"title": "t", "body": "b"})
    done = fake.add_command(row["id"], status="done")
    with client.websocket_connect("/devices/socket", headers=_auth(row)) as ws:
        ws.send_json(HELLO)
        assert ws.receive_json()["type"] == "welcome"
        got = [ws.receive_json(), ws.receive_json()]
    assert got == [
        {
            "type": "invoke",
            "id": str(first["id"]),
            "action": "receive",
            "args": {"url": "https://a.example"},
            "expires_at": first["expires_at"].isoformat(),
        },
        {
            "type": "invoke",
            "id": str(second["id"]),
            "action": "notify",
            "args": {"title": "t", "body": "b"},
            "expires_at": second["expires_at"].isoformat(),
        },
    ]
    assert [fake.commands[c["id"]]["status"] for c in (first, late, second, done)] == [
        "sent",
        "expired",
        "sent",
        "done",
    ]


def test_a_wake_sends_what_was_inserted_since_welcome(client, fake):
    row = fake.add()
    with client.websocket_connect("/devices/socket", headers=_auth(row)) as ws:
        ws.send_json(HELLO)
        ws.receive_json()
        command = fake.add_command(row["id"])
        ws.portal.call(live.wake, row["id"])
        frame = ws.receive_json()
    assert frame["type"] == "invoke" and frame["id"] == str(command["id"])
    assert fake.commands[command["id"]]["status"] == "sent"


def test_a_superseded_socket_claims_nothing(client, fake):
    row = fake.add()
    with client.websocket_connect("/devices/socket", headers=_auth(row)) as ws:
        ws.send_json(HELLO)
        ws.receive_json()
        fake.rows[row["id"]]["conn_id"] = uuid.uuid4()
        command = fake.add_command(row["id"])
        ws.portal.call(live.wake, row["id"])
        ws.send_json({"type": "pong"})
        frames, code = _frames_until_closed(ws)
    assert frames == [] and code == 4409
    assert fake.commands[command["id"]]["status"] == "pending"


def test_the_socket_unregisters_its_wake_when_it_ends(client, fake):
    row = fake.add()
    with client.websocket_connect("/devices/socket", headers=_auth(row)) as ws:
        ws.send_json(HELLO)
        ws.receive_json()
        assert row["id"] in live._wakers
    assert row["id"] not in live._wakers


class RecordingPool:
    def __init__(self) -> None:
        self.sql: list[str] = []

    async def fetch(self, sql: str, *args: Any) -> list:
        self.sql.append(sql)
        return []


async def test_claim_sql_claims_only_while_this_connection_owns_the_device(monkeypatch):
    pool = RecordingPool()
    monkeypatch.setattr(store, "get_pool", lambda: pool)
    assert await store.claim(uuid.uuid4(), uuid.uuid4()) == []
    sql = " ".join(pool.sql[0].split())
    assert "WHERE id = $1 AND conn_id = $2" in sql
    assert "status = 'expired'" in sql and "expires_at <= NOW()" in sql
    assert "c.expires_at > NOW()" in sql and "ORDER BY created_at" in sql


def test_result_from_the_owning_socket_marks_done_or_failed(client, fake):
    row = fake.add()
    ok = fake.add_command(row["id"])
    bad = fake.add_command(row["id"])
    with client.websocket_connect("/devices/socket", headers=_auth(row)) as ws:
        ws.send_json(HELLO)
        ws.receive_json()
        ws.receive_json()
        ws.receive_json()
        ws.send_json({"type": "result", "id": str(ok["id"]), "ok": True})
        ws.send_json({"type": "result", "id": str(bad["id"]), "ok": False, "error": "e" * 500})
    done = fake.commands[ok["id"]]
    assert (done["status"], done["done_at"]) == ("done", NOW)
    assert done["result"] == {"ok": True, "error": None}
    assert fake.commands[bad["id"]]["status"] == "failed"
    assert fake.commands[bad["id"]]["result"] == {"ok": False, "error": "e" * 200}


def test_a_results_error_loses_nuls_and_lone_surrogates():
    command_id = uuid.uuid4()
    frame = {"type": "result", "id": str(command_id), "ok": False, "error": "no\x00 lock \ud800"}
    assert service.frame_result(frame) == (command_id, False, "no lock ?")


def test_the_socket_stores_a_results_error_without_nuls_or_lone_surrogates(client, fake):
    row = fake.add()
    command = fake.add_command(row["id"])
    frame = {"type": "result", "id": str(command["id"]), "ok": False, "error": "no\x00 lock \ud800"}
    with client.websocket_connect("/devices/socket", headers=_auth(row)) as ws:
        ws.send_json(HELLO)
        ws.receive_json()
        ws.receive_json()
        ws.send_text(json.dumps(frame))
    assert fake.commands[command["id"]]["status"] == "failed"
    assert fake.commands[command["id"]]["result"] == {"ok": False, "error": "no lock ?"}


def test_result_for_another_devices_or_an_unsent_command_is_ignored(client, fake):
    row = fake.add()
    other = fake.add("Other")
    theirs = fake.add_command(other["id"], status="sent")
    waiting = fake.add_command(row["id"], status="failed")
    with client.websocket_connect("/devices/socket", headers=_auth(row)) as ws:
        ws.send_json(HELLO)
        ws.receive_json()
        ws.send_json({"type": "result", "id": str(theirs["id"]), "ok": True})
        ws.send_json({"type": "result", "id": str(waiting["id"]), "ok": True})
        ws.send_json({"type": "result", "id": "not-a-uuid", "ok": True})
        ws.send_json({"type": "state", "state": "idle"})
    assert fake.commands[theirs["id"]]["status"] == "sent"
    assert fake.commands[waiting["id"]]["status"] == "failed"
    assert fake.rows[row["id"]]["state"] == "idle"
    assert fake.rows[row["id"]]["conn_id"] is None


async def test_result_from_a_non_owner_changes_nothing(fake):
    row = _online(fake)
    command = fake.add_command(row["id"], status="sent")
    frame = {"type": "result", "id": str(command["id"]), "ok": True}
    assert await service.record(row["id"], uuid.uuid4(), frame) is False
    assert fake.commands[command["id"]]["status"] == "sent"


@pytest.mark.parametrize(
    "frame",
    [
        {"type": "result", "id": str(uuid.uuid4())},
        {"type": "result", "id": str(uuid.uuid4()), "ok": "yes"},
        {"type": "result", "ok": True},
        {"type": "results", "id": str(uuid.uuid4()), "ok": True},
    ],
)
def test_frame_result_refuses_malformed_frames(frame):
    assert service.frame_result(frame) is None


async def test_notify_the_device_shows_returns_device_and_sends_no_push(fake, pushes, monkeypatch):
    monkeypatch.setattr(service, "NOTIFY_WAIT_S", 0)
    row = _online(fake)
    fake.on_insert = lambda c: c.update(status="done")
    out = await service.send(row["id"], "notify", text="body", title="Title")
    assert out | {"id": None} == {
        "id": None,
        "status": "done",
        "device_online": True,
        "delivered": "device",
    }
    command = fake.commands[uuid.UUID(out["id"])]
    assert command["action"] == "notify" and command["args"] == {"title": "Title", "body": "body"}
    assert command["expires_at"] == NOW + timedelta(seconds=8)
    assert pushes == []


async def test_notify_with_no_answer_falls_back_to_the_phone(fake, pushes, monkeypatch):
    monkeypatch.setattr(service, "NOTIFY_WAIT_S", 0)
    row = _online(fake)
    out = await service.send(
        row["id"], "notify", url="https://example.com", text="body", title="Title"
    )
    assert out["status"] == "expired" and out["delivered"] == "phone"
    command = fake.commands[uuid.UUID(out["id"])]
    assert (command["status"], command["fallback"]) == ("expired", "pushover")
    assert pushes == [("asked", "Title", "body\nhttps://example.com", "https://example.com")]


async def test_a_failed_notify_falls_back_without_waiting_out_the_clock(fake, pushes, monkeypatch):
    monkeypatch.setattr(service, "NOTIFY_WAIT_S", 3600)

    async def no_sleep(seconds):
        raise AssertionError("kept polling after the device failed")

    monkeypatch.setattr(service.asyncio, "sleep", no_sleep)
    row = _online(fake)
    fake.on_insert = lambda c: c.update(status="failed")
    out = await service.send(row["id"], "notify", text="body", title="Title")
    assert out["delivered"] == "phone"
    assert fake.commands[uuid.UUID(out["id"])]["fallback"] == "pushover"


async def test_notify_waits_by_polling_until_the_device_answers(fake, pushes, monkeypatch):
    monkeypatch.setattr(service, "NOTIFY_POLL_S", 0)
    row = _online(fake)
    polls = 0
    real_status = fake.command_status

    async def status(command_id):
        nonlocal polls
        polls += 1
        if polls == 3:
            fake.commands[command_id]["status"] = "done"
        return await real_status(command_id)

    monkeypatch.setattr(store, "command_status", status)
    out = await service.send(row["id"], "notify", text="body", title="Title")
    assert out["delivered"] == "device" and polls == 3
    assert pushes == []


async def test_notify_answered_just_before_the_fallback_counts_as_device(fake, pushes, monkeypatch):
    monkeypatch.setattr(service, "NOTIFY_WAIT_S", 0)
    row = _online(fake)
    real_expire = fake.expire_for_fallback

    async def expire(command_id):
        fake.commands[command_id]["status"] = "done"
        return await real_expire(command_id)

    monkeypatch.setattr(store, "expire_for_fallback", expire)
    out = await service.send(row["id"], "notify", text="body", title="Title")
    assert out["delivered"] == "device" and pushes == []


async def test_notify_to_an_offline_device_skips_the_wait(fake, pushes, monkeypatch):
    async def never(command_id):
        raise AssertionError("waited for an offline device")

    async def never_expire(command_id):
        raise AssertionError("updated a row that was inserted expired")

    monkeypatch.setattr(service, "_reached_done", never)
    monkeypatch.setattr(store, "expire_for_fallback", never_expire)
    row = fake.add()
    out = await service.send(row["id"], "notify", text="body", title="Title")
    assert out["device_online"] is False and out["delivered"] == "phone"
    assert out["status"] == "expired"
    command = fake.commands[uuid.UUID(out["id"])]
    assert (command["status"], command["fallback"]) == ("expired", "pushover")
    assert pushes == [("asked", "Title", "body", None)]


async def test_notify_reports_none_when_the_push_fails_too(fake, monkeypatch):
    async def refused(*args, **kwargs):
        return False

    monkeypatch.setattr(notices, "notify_simple", refused)
    row = fake.add()
    out = await service.send(row["id"], "notify", text="body", title="Title")
    assert out["delivered"] == "none"


async def test_notify_simple_sends_the_url_as_its_url_ref(monkeypatch):
    seen = {}

    class Resp:
        is_success = True
        status_code = 200

    class Client:
        async def post(self, url, json, headers, timeout):
            seen.update(json)
            return Resp()

    monkeypatch.setattr(notices, "get_client", lambda: Client())
    assert await notices.notify_simple("routine", "t", "b", {"job": "j"}, url="https://x.dev")
    assert seen["refs"] == {"job": "j", "url": "https://x.dev"}
    await notices.notify_simple("routine", "t", "b")
    assert seen["refs"] == {}
    await notices.notify_simple("asked", "t", "b", url="https://x.dev")
    assert (seen["refs"], seen["url"]) == ({}, "https://x.dev")


async def test_wakes_reach_only_the_registered_connection():
    device, conn, newer = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    old = live.register(device, conn)
    new = live.register(device, newer)
    live.unregister(device, conn)
    live._on_command(None, 0, live.CHANNEL, str(device))
    live._on_command(None, 0, live.CHANNEL, "garbage")
    assert new.is_set() and not old.is_set()
    live.unregister(device, newer)
    assert device not in live._wakers


def test_a_notify_expires_inside_the_wait():
    """A notify's TTL ends before the fallback wait, so a shown notify is answered before it."""
    assert service.NOTIFY_TTL_S < service.NOTIFY_WAIT_S


async def test_listener_wakes_every_socket_once_it_connects(monkeypatch):
    wake = live.register(device := uuid.uuid4(), uuid.uuid4())

    class Conn:
        async def add_listener(self, channel, callback):
            assert channel == "device_command"

        def is_closed(self):
            return True

    async def connect(dsn):
        return Conn()

    async def stop(seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(live.asyncpg, "connect", connect)
    monkeypatch.setattr(live.asyncio, "sleep", stop)
    try:
        with pytest.raises(asyncio.CancelledError):
            await live._listen_forever()
        assert wake.is_set()
    finally:
        live._wakers.pop(device, None)


async def test_listener_keep_alive_times_out(monkeypatch):
    calls: list[tuple] = []

    class Conn:
        async def add_listener(self, channel, callback):
            pass

        def is_closed(self):
            return False

        async def execute(self, sql, timeout=None):
            calls.append(("execute", timeout))
            raise TimeoutError

        async def close(self, timeout=None):
            raise AssertionError("a graceful close can hang on a half-open connection")

        def terminate(self):
            calls.append(("terminate",))

    async def connect(dsn):
        return Conn()

    sleeps: list[float] = []

    async def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) > 1:
            raise asyncio.CancelledError

    monkeypatch.setattr(live.asyncpg, "connect", connect)
    monkeypatch.setattr(live.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await live._listen_forever()
    assert calls == [("execute", live.KEEPALIVE_TIMEOUT_S), ("terminate",)]
    assert sleeps == [15, 5]


async def test_stop_waits_for_the_listener_to_end(monkeypatch):
    monkeypatch.setattr(live.settings, "database_url", "postgresql://x")
    ended = asyncio.Event()

    async def listen():
        try:
            await asyncio.Event().wait()
        finally:
            ended.set()

    monkeypatch.setattr(live, "_listen_forever", listen)
    await live.start()
    await asyncio.sleep(0)
    await live.stop()
    assert ended.is_set() and live._task is None


async def _tool(args: dict[str, Any]) -> Any:
    out = await device_tools.handle("send_to_device", args)
    return out if out.startswith("Error") else json.loads(out)


async def test_tool_picks_the_active_device_over_a_more_recent_idle_one(fake):
    _online(fake, "Laptop", state="idle", last_seen_at=NOW)
    desk = _online(fake, "Desk", state="active", last_seen_at=NOW - timedelta(seconds=30))
    out = await _tool({"kind": "link", "url": "https://example.com"})
    assert out["device"] == "Desk"
    command = fake.commands[uuid.UUID(out["id"])]
    assert command["device_id"] == desk["id"] and command["requested_by"] == "chat"


async def test_tool_without_an_active_device_picks_the_latest_heard(fake):
    _online(fake, "Laptop", state="locked", last_seen_at=NOW - timedelta(seconds=30))
    _online(fake, "Desk", state=None, last_seen_at=NOW)
    fake.add("Offline", state="active", last_seen_at=NOW)
    assert (await _tool({"kind": "text", "text": "hi"}))["device"] == "Desk"


async def test_tool_matches_a_named_device_in_any_case_or_by_id(fake):
    _online(fake, "Desk", state="active")
    laptop = fake.add("Laptop")
    by_name = await _tool({"kind": "text", "text": "hi", "device": "lAPTOP"})
    by_id = await _tool({"kind": "text", "text": "hi", "device": str(laptop["id"])})
    assert by_name["device"] == by_id["device"] == "Laptop"
    assert by_name["device_online"] is False


async def test_tool_unknown_device_is_an_error_naming_the_approved_devices(fake):
    fake.add("Desk")
    fake.add("Stranger", approved=False)
    out = await _tool({"kind": "text", "text": "hi", "device": "Toaster"})
    assert out.startswith("Error") and "Desk" in out and "Stranger" not in out
    assert fake.commands == {}


async def test_tool_skips_online_devices_that_do_not_take_the_action(fake):
    _online(fake, "Display", state="active", actions=["receive"])
    _online(fake, "Desk", state="idle", last_seen_at=NOW - timedelta(seconds=30))
    fake.on_insert = lambda c: c.update(status="done")
    out = await _tool({"kind": "notify", "title": "T", "text": "B"})
    assert out["device"] == "Desk" and out["delivered"] == "device"


async def test_tool_named_device_that_does_not_take_the_action_is_an_error(fake):
    _online(fake, "Display", actions=["notify"])
    out = await _tool({"kind": "link", "url": "https://example.com", "device": "display"})
    assert out.startswith("Error") and "receive" in out
    assert fake.commands == {}


@pytest.mark.parametrize(
    "args",
    [
        {"kind": "link", "url": "http://[::1"},
        {"kind": "text", "text": "hi", "device": 3},
        {"kind": "text", "text": ["hi"]},
        {"kind": 1, "text": "hi"},
        {"kind": "link", "url": "https://example.com", "text": "and this"},
        {"kind": "text", "text": "hi", "url": "https://example.com"},
    ],
)
async def test_tool_bad_arguments_are_errors_not_exceptions(fake, pushes, args):
    _online(fake, "Desk")
    out = await _tool(args)
    assert out.startswith("Error") and fake.commands == {} and pushes == []


async def test_tool_with_no_device_online_errors_for_a_link(fake):
    fake.add("Desk")
    fake.add("Pending", approved=False)
    out = await _tool({"kind": "link", "url": "https://example.com"})
    assert out.startswith("Error") and "Desk" in out and "Pending" not in out
    assert fake.commands == {}


async def test_tool_with_no_device_online_sends_a_notify_to_the_phone(fake, pushes):
    fake.add("Desk")
    out = await _tool({"kind": "notify", "title": "T", "text": "B"})
    assert out == {"device": None, "delivered": "phone"}
    assert pushes == [("asked", "T", "B", None)] and fake.commands == {}


async def test_tool_validates_before_anything_else(fake, pushes):
    out = await _tool({"kind": "link", "url": "javascript:alert(1)"})
    assert out.startswith("Error") and fake.commands == {} and pushes == []
