"""`waits_world.World` with the writes merging makes: card events, cards, jobs and locks."""

import asyncio
import json
import re
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple
from unittest.mock import AsyncMock

from app.backlog import store as backlog
from app.board import service
from app.jobs import store as jobs
from app.learning import service as learning
from tests.merge_gateway import MERGE_SHA, Gateway
from tests.waits_world import HOUR, World, uid

KINDS = (
    "merge_sent",
    "merge_unsent",
    "merged_here",
    "merge_refused",
    "went_live",
    "not_live",
    "no_deploy",
    "undo_opened",
    "undoes",
)
ACTORS = ("pryce", "sazed:github")
_OFF = ("dismissed", "stale", "parked")
_PRESSED = ("merge_sent", "merge_unsent", "merged_here")
_CONNECTIONS: ContextVar[int] = ContextVar("connections", default=0)


class Card(NamedTuple):
    id: str
    uuid: uuid.UUID
    number: int
    head: str


def _uuids(args) -> list[uuid.UUID]:
    found = []
    for arg in args:
        for value in arg if isinstance(arg, list) else [arg]:
            try:
                found.append(value if isinstance(value, uuid.UUID) else uuid.UUID(value))
            except (ValueError, TypeError, AttributeError):
                pass
    return found


class Conn:
    """One connection: its open transaction's undo steps and the advisory locks it holds."""

    def __init__(self, world: "Garden") -> None:
        self.world = world
        self.depth = 0
        self.journal: list = []
        self.held: list[asyncio.Lock] = []

    async def __aenter__(self):
        self.token = _CONNECTIONS.set(_CONNECTIONS.get() + 1)
        return self

    async def __aexit__(self, *exc):
        _CONNECTIONS.reset(self.token)
        return False

    def transaction(self):
        conn = self

        class Transaction:
            async def __aenter__(self):
                conn.depth += 1
                return conn

            async def __aexit__(self, kind, *exc):
                conn.depth -= 1
                if conn.depth == 0:
                    if kind is not None:
                        for undo in reversed(conn.journal):
                            undo()
                    conn.journal.clear()
                    while conn.held:
                        conn.held.pop().release()
                return False

        return Transaction()

    async def execute(self, sql, *args):
        return (await self.world.run(self, "execute", sql, args))[0]

    async def fetch(self, sql, *args):
        return (await self.world.run(self, "fetch", sql, args))[0]

    async def fetchrow(self, sql, *args):
        return (await self.world.run(self, "fetchrow", sql, args))[0]

    async def fetchval(self, sql, *args):
        return (await self.world.run(self, "fetchval", sql, args))[0]


class Garden(World):
    def __init__(self, monkeypatch) -> None:
        super().__init__(monkeypatch)
        self.repo = f"someone/garden-{uuid.uuid4().hex[:8]}"
        self.events: list[dict] = []
        self.reviews: dict[int, dict] = {}
        self.outcomes: list[tuple] = []
        self.locks: dict[str, asyncio.Lock] = {}
        self.fail_on: str | None = None
        self.gateway = Gateway(monkeypatch)
        self.gateway.watch = _CONNECTIONS.get
        for name, value in (
            ("items", self._items),
            ("latest_review", self._latest_review),
            ("save_pr_snapshot", self._save_snapshot),
            ("record_pr_failure", AsyncMock()),
        ):
            monkeypatch.setattr(service.store, name, value)
        for name in (
            "get_item",
            "create_item",
            "update_item",
            "write_item",
            "link_pr",
            "lock_status",
            "lock_item",
            "close_for_merged_pr",
        ):
            monkeypatch.setattr(backlog, name, getattr(self, f"_{name}"))
        monkeypatch.setattr(backlog, "normalize_ranks", AsyncMock())
        monkeypatch.setattr(jobs, "get_job", self._get_job)
        monkeypatch.setattr(jobs, "update_outcome", self._update_outcome)
        monkeypatch.setattr(jobs, "settle_ancestors", AsyncMock())
        monkeypatch.setattr(learning, "record", AsyncMock())

    def acquire(self) -> Conn:
        return Conn(self)

    async def execute(self, sql, *args):
        return await Conn(self).execute(sql, *args)

    async def fetch(self, sql, *args):
        return await Conn(self).fetch(sql, *args)

    async def fetchrow(self, sql, *args):
        return await Conn(self).fetchrow(sql, *args)

    async def fetchval(self, sql, *args):
        return await Conn(self).fetchval(sql, *args)

    async def run(self, conn: Conn, how: str, sql: str, args: tuple) -> tuple[Any]:
        words = " ".join(sql.split()).lower()
        if "advisory" in words:
            return (await self._lock(conn, words, args),)
        if "insert into card_events" in words:
            row = self._insert_event(conn, sql, args)
            if how == "execute":
                return (f"INSERT 0 {int(row is not None)}",)
            if how == "fetch":
                return ([row] if row else [],)
            return ((row if how == "fetchrow" else row["id"]) if row else None,)
        assert not words.startswith(("insert", "update", "delete")), f"unfaked write: {words}"
        if "card_events" in words:
            rows = self._read_events(words, args)
        elif words.startswith("select * from projects"):
            if how == "fetchrow":
                return (await super().fetchrow(sql, *args),)
            rows = await super().fetch(sql, *args)
        elif words.startswith("select * from workstreams"):
            rows = await super().fetch(sql, *args)
        elif "projects" in words and "workstreams" in words:
            rows = self._homes_of(args)
        elif "from backlog_items" in words:
            rows = [dict(i) for i in self.items if i["id"] in _uuids(args)]
        else:
            rows = []
        if how == "fetch":
            return (rows,)
        first = rows[0] if rows else None
        if how == "fetchval" and first:
            return (next(iter(first.values())),)
        return (first,)

    async def _lock(self, conn: Conn, words: str, args: tuple) -> Any:
        key = str(args or re.findall(r"'([^']*)'", words))
        lock = self.locks.setdefault(key, asyncio.Lock())
        if "unlock" in words:
            if lock in conn.held:
                conn.held.remove(lock)
                lock.release()
            return True
        if "try" in words and lock.locked() and lock not in conn.held:
            return False
        if lock not in conn.held:
            await asyncio.wait_for(lock.acquire(), 5)
            conn.held.append(lock)
            if "xact" in words and not conn.depth:
                conn.held.pop().release()
        return True

    def _insert_event(self, conn: Conn, sql: str, args: tuple) -> dict | None:
        literals = re.findall(r"'([^']*)'", sql)
        texts = [a for a in args if isinstance(a, str)]
        kind = next(v for v in [*texts, *literals] if v in KINDS)
        actor = next(v for v in [*texts, *literals] if v in ACTORS)
        detail = next(
            (a for a in args if isinstance(a, dict) or (isinstance(a, str) and a[:1] == "{")), {}
        )
        detail = json.loads(detail) if isinstance(detail, str) else detail
        [item_id] = _uuids(args)[:1]
        if "not exists" in sql.lower() and self.events_of(kind, item_id):
            return None
        if kind == self.fail_on:
            self.fail_on = None
            raise RuntimeError(f"could not write {kind}")
        row = {
            "id": len(self.events) + 1,
            "item_id": item_id,
            "at": next((a for a in args if isinstance(a, datetime)), datetime.now(UTC)),
            "kind": kind,
            "actor": actor,
            "detail": detail,
        }
        self.events.append(row)
        if conn.depth:
            conn.journal.append(lambda: self.events.remove(row))
        return row

    def _read_events(self, words: str, args: tuple) -> list[dict]:
        ids = _uuids(args)
        items = {i["id"]: i for i in self.items}
        wanted = [a for a in args if isinstance(a, str) and a in KINDS]
        for arg in args:
            if isinstance(arg, list | tuple):
                wanted += [a for a in arg if a in KINDS]
        wanted = wanted or [v for v in re.findall(r"'([^']*)'", words) if v in KINDS]
        since = [a for a in args if isinstance(a, datetime)] if "at >" in words else []
        return [
            items.get(e["item_id"], {})
            | e
            | {
                "detail": json.dumps(e["detail"]),
                "repo": e["detail"].get("repo"),
                "number": e["detail"].get("number"),
            }
            for e in sorted(self.events, key=lambda e: (e["at"], e["id"]))
            if (not ids or e["item_id"] in ids)
            and (not wanted or e["kind"] in wanted)
            and (not since or e["at"] > min(since))
        ]

    def _homes_of(self, args: tuple) -> list[dict]:
        projects = {p["id"]: p for p in self.projects}
        wanted = _uuids(args)
        return [
            {
                "workstream_id": step["id"],
                "id": step["project_id"],
                "slug": projects[step["project_id"]]["slug"],
                "title": projects[step["project_id"]]["title"],
                "name": projects[step["project_id"]]["title"],
            }
            for step in self.steps
            if not wanted or step["id"] in wanted
        ]

    def item(self, item_id: uuid.UUID) -> dict | None:
        return next((i for i in self.items if i["id"] == item_id), None)

    async def _items(self) -> list[dict]:
        return [i for i in self.items if i["status"] not in _OFF]

    async def _latest_review(self, repo: str, number: int) -> dict | None:
        return self.reviews.get(number)

    async def _save_snapshot(self, key, snap) -> None:
        stamp = datetime.now(UTC)
        self.snaps[key] = snap | {"fetched_at": stamp, "attempted_at": stamp, "failures": 0}

    async def _get_item(self, item_id, db=None) -> dict | None:
        row = self.item(item_id)
        return None if row is None else {"job_status": None, "job_meta": None} | dict(row)

    def _write(self, db, row: dict, fields: dict) -> None:
        before = dict(row)
        row.update(fields, updated_at=datetime.now(UTC))
        if isinstance(db, Conn) and db.depth:
            db.journal.append(lambda: (row.clear(), row.update(before)))

    async def _create_item(self, *, type_, title, source, db=None, **fields) -> dict:
        stamp = datetime.now(UTC)
        row = dict.fromkeys(self.items[0]) | {
            "id": uuid.uuid4(),
            "type": type_,
            "status": "new",
            "title": title,
            "source": source,
            "summary": "",
            "why": "",
            "repos": [],
            "created_at": stamp,
            "updated_at": stamp,
        }
        row |= {k: v for k, v in fields.items() if v is not None}
        row["id"] = row.pop("item_id", None) or row["id"]
        self.items.append(row)
        if isinstance(db, Conn) and db.depth:
            db.journal.append(lambda: self.items.remove(row))
        return dict(row)

    async def _update_item(self, item_id, **fields) -> dict | None:
        row = self.item(item_id)
        if row is None:
            return None
        self._write(None, row, fields)
        return dict(row)

    async def _write_item(self, db, item_id, **fields) -> bool:
        row = self.item(item_id)
        if row is not None:
            self._write(db, row, fields)
        return row is not None

    async def _link_pr(self, conn, item_id, repo, number, branch) -> bool:
        row = self.item(item_id)
        if row is None or row["pr_number"] or row["status"] not in backlog.OPEN:
            return False
        fields = {"pr_repo": repo, "pr_number": number, "session_branch": branch}
        self._write(conn, row, fields)
        return True

    async def _lock_status(self, conn, item_id) -> str | None:
        row = self.item(item_id)
        return row and row["status"]

    async def _lock_item(self, conn, item_id) -> dict:
        return {k: self.item(item_id).get(k) for k in ("status", "session_label", "note")}

    async def _close_for_merged_pr(self, repo: str, number: int) -> list[uuid.UUID]:
        closed = []
        for row in self.items:
            on = (row["pr_repo"] or "").lower() == repo.lower() and row["pr_number"] == number
            if on and row["status"] in backlog.OPEN:
                stamp = datetime.now(UTC)
                row.update(status="done", decided_at=stamp, updated_at=stamp)
                closed.append(row["id"])
        return closed

    async def _get_job(self, job_id) -> dict | None:
        return next((j for chain in self.chains.values() for j in chain if j["id"] == job_id), None)

    async def _update_outcome(self, job_id, result, patch) -> None:
        self.outcomes.append((job_id, patch))
        if job := await self._get_job(job_id):
            job["meta"] = job["meta"] | patch

    def ready(
        self,
        key: str = "beds",
        step: str | None = None,
        *,
        title: str = "Water the beds",
        verdict: str | None = "approve",
        ago=HOUR,
        **pull,
    ) -> Card:
        """An open card on an open pull request, both on GitHub and in the last snapshot."""
        number = 10 + len(self.gateway.pulls)
        head = uid(f"head:{key}").hex + "a" * 8
        self.gateway.open(self.repo, number, head=head, title=title, **pull)
        self.snaps[(self.repo, number)] = {
            "repo": self.repo,
            "number": number,
            "state": "open",
            "head_sha": head,
            "merged_at": None,
            "additions": 40,
            "deletions": 3,
            "checks": {"state": "passing", "passed": 2, "total": 2, "runs": []},
            "review_verdict": verdict,
            "review_source": "review-light" if verdict else None,
            "review_url": None,
            "fetched_at": self.now,
            "attempted_at": self.now,
            "failures": 0,
        }
        card_id = self.card(
            key,
            step,
            ago=ago,
            title=title,
            pr_repo=self.repo,
            pr_number=number,
            summary="",
            why="",
            note=None,
        )
        return Card(card_id, uid(key), number, head)

    def worker_job(self, card: Card) -> uuid.UUID:
        """Put a finished worker job, whose pull request it is, behind the card."""
        job = self._job(f"worker:{card.number}", "succeeded", HOUR)
        job["finished_at"] = job["created_at"]
        job["params"] = {"repo": self.repo}
        job["meta"] = {"pr_number": card.number, "ci_state": "success", "head_sha": card.head}
        self.chains[card.uuid] = [job]
        self.item(card.uuid).update(status="approved", job_id=job["id"])
        return job["id"]

    def pull(self, card: Card) -> dict:
        return self.gateway.pulls[(self.repo, card.number)]

    def events_of(self, kind: str, item_id: uuid.UUID | None = None) -> list[dict]:
        return [
            e
            for e in self.events
            if e["kind"] == kind and (item_id is None or e["item_id"] == item_id)
        ]

    def happened(self, card: Card, kind: str, ago: timedelta, **detail) -> None:
        self.events.append(
            {
                "id": len(self.events) + 1,
                "item_id": card.uuid,
                "at": datetime.now(UTC) - ago,
                "kind": kind,
                "actor": "pryce" if kind in _PRESSED else "sazed:github",
                "detail": {"repo": self.repo, "number": card.number} | detail,
            }
        )

    def sent(self, card: Card, ago: timedelta, head: str | None = None) -> None:
        """The mark a press leaves before it sends the merge."""
        self.happened(card, "merge_sent", ago, head_sha=head or card.head, base="main")

    def backdate(self, card: Card, **delta) -> None:
        """Move only the card's events back in time."""
        for event in self.events:
            if event["item_id"] == card.uuid:
                event["at"] -= timedelta(**delta)

    def merged(self, card: Card, ago: timedelta = HOUR, *, here: bool = True) -> None:
        """The card as it stands `ago` after its pull request merged."""
        at = datetime.now(UTC) - ago
        self.gateway.merge_it(self.repo, card.number)
        self.pull(card)["merged_at"] = at.isoformat()
        self.snaps[(self.repo, card.number)] |= {"state": "merged", "merged_at": at}
        self.item(card.uuid).update(status="done", decided_at=at, updated_at=at)
        if here:
            self.happened(card, "merged_here", ago, sha=MERGE_SHA, head_sha=card.head, base="main")

    def age(self, card: Card, **delta) -> None:
        """Move everything that was recorded about the card's merge back in time."""
        back = timedelta(**delta)
        for event in self.events:
            if event["item_id"] == card.uuid:
                event["at"] -= back
        at = datetime.now(UTC) - back
        self.pull(card)["merged_at"] = at.isoformat()
        self.snaps[(self.repo, card.number)]["merged_at"] = at
        self.item(card.uuid)["decided_at"] = at
