"""A board faked at its stores, for the reads that carry `waits`: cards, projects, road maps."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

from fastapi.encoders import jsonable_encoder

from app import db
from app.board import live, plan_map, plans, projects, service
from app.board.plan_map import MapError
from app.jobs import store as jobs

HOUR, DAY = timedelta(hours=1), timedelta(days=1)
REPO = "someone/garden"
_IDS = uuid.UUID("22222222-2222-2222-2222-222222222222")
_EMPTY = (
    "effort impact rank job_id workstream_id plan_id plan_section plan_version part short "
    "short_for opening session_label session_branch pr_repo pr_number decided_at"
)


def uid(key: str) -> uuid.UUID:
    return uuid.uuid5(_IDS, key)


def item_id(key: str) -> str:
    return f"item:{uid(key)}"


def stop(sid: str, *cards: str, **fields) -> dict:
    """A road stop, linked to the cards with these ids."""
    out = {"id": sid, "lane": "main", "title": f"Stop {sid}"} | fields
    return out | ({"links": list(cards)} if cards else {})


class World:
    """Rows as the stores return them, and the three project answers and the feed read back."""

    def __init__(self, monkeypatch) -> None:
        self.now = datetime.now(UTC).replace(microsecond=0)
        self.projects: list[dict] = []
        self.steps: list[dict] = []
        self.items: list[dict] = []
        self.chains: dict = {}
        self.snaps: dict = {}
        self.states: dict = {}
        self.questions: dict = {}
        self.active: list[dict] = []
        self.working: list[dict] = []
        self.roads: dict[str, dict] = {}
        self.project_reads = 0
        store = service.store
        monkeypatch.setattr(db, "_pool", self)
        for owner, name, value in (
            (store, "items", self.items),
            (store, "chains", self.chains),
            (store, "active_jobs", self.active),
            (store, "working_jobs", self.working),
            (store, "pr_snapshots", self.snaps),
            (store, "last_moves", {}),
            (store, "questions", self.questions),
            (service.events, "states", self.states),
            (service.sessions_store, "recent", []),
            (jobs, "get_recent_events", []),
            (live.record, "confirmations_pending", 0),
        ):
            monkeypatch.setattr(owner, name, AsyncMock(return_value=value))
        monkeypatch.setattr(service.sessions_store, "projects_by_workstream", self._homes)
        monkeypatch.setattr(plans, "current_maps", self._current_maps)
        monkeypatch.setattr(plans, "get_map", self._get_map)

    async def fetch(self, sql, *args):
        words = " ".join(sql.split())
        if words.startswith("SELECT * FROM projects"):
            self.project_reads += 1
            return [dict(p) for p in self.projects if args[0] or p["state"] in ("active", "paused")]
        if words.startswith("SELECT * FROM workstreams"):
            return [dict(s) for s in self.steps]
        return []

    async def fetchrow(self, sql, *args):
        if " ".join(sql.split()).startswith("SELECT * FROM projects"):
            return next((dict(p) for p in self.projects if p["slug"] == args[0]), None)
        return None

    async def fetchval(self, sql, *args):
        return None

    async def _homes(self) -> dict:
        by_id = {p["id"]: {"slug": p["slug"], "title": p["title"]} for p in self.projects}
        return {str(s["id"]): by_id[s["project_id"]] for s in self.steps}

    def _resolved(self, slug: str, cards: list[dict]) -> dict:
        return plan_map.resolve(self.roads[slug], cards, [], str(uid(f"road:{slug}")))

    async def _current_maps(self, slugs, cards):
        return {s: self._resolved(s, cards) for s in slugs if s in self.roads}

    async def _get_map(self, slug, version=None, *, cards=None):
        if slug not in self.roads:
            raise MapError(f"no plan {slug!r}", 404)
        cards = await service.cards(all_done=True) if cards is None else cards
        return {"slug": slug, "version": 1, "map": self._resolved(slug, cards)}

    def project(self, slug, *, state="active", age=DAY, parts=(), road=None) -> str:
        """A project with one open step; the step's id. A map only with `parts` or `road`."""
        stored = None
        if parts or road:
            drawn = [{"id": p, "name": p.title(), "what": "Somewhere"} for p in parts or ["place"]]
            named = {"road": road} if road else {}
            stored = json.dumps({"parts": drawn, "links": []} | named)
        made = self.now - age
        self.projects.append(
            {
                "id": uid(f"project:{slug}"),
                "slug": slug,
                "title": slug.title(),
                "summary": "",
                "state": state,
                "rank": len(self.projects) + 1,
                "repos": [],
                "plan": None,
                "latest_update": None,
                "latest_update_at": None,
                "updated_at": made,
                "created_at": made,
                "map": stored,
                "map_version": 1 if stored else 0,
                "map_saved_at": made if stored else None,
            }
        )
        return self.step(slug)

    def step(self, slug, *, state="open") -> str:
        sid = uid(f"step:{slug}:{len(self.steps)}")
        self.steps.append(
            {
                "id": sid,
                "project_id": uid(f"project:{slug}"),
                "title": "A walk",
                "summary": "",
                "position": len(self.steps) + 1,
                "state": state,
                "depends_on": [],
            }
        )
        return str(sid)

    def road(self, slug, *stops, edges=()) -> None:
        self.roads[slug] = {
            "lanes": [{"id": "main", "name": "Main"}],
            "stops": list(stops),
            "edges": [{"from": a, "to": b} for a, b in edges],
        }

    def card(self, key, step=None, *, ago=HOUR, title=None, **cols) -> str:
        """A card filed under `step`, or on no project; `ago` is how long since its row changed."""
        row = dict.fromkeys(_EMPTY.split()) | {
            "id": uid(key),
            "type": "planned",
            "status": "shortlisted",
            "title": title or f"Do the {key}",
            "repos": [],
            "workstream_id": uuid.UUID(step) if step else None,
            "created_at": self.now - 90 * DAY,
            "updated_at": self.now - ago,
        }
        self.items.append(row | cols)
        return item_id(key)

    def merge(self, key, step=None, *, checks="passing", verdict=None, **cols) -> str:
        number = len(self.snaps) + 1
        self.snaps[(REPO, number)] = {
            "repo": REPO,
            "number": number,
            "state": "open",
            "head_sha": "abc",
            "merged_at": None,
            "additions": 1,
            "deletions": 1,
            "checks": {"state": checks, "passed": 0, "total": 0, "runs": []},
            "review_verdict": verdict,
            "review_source": "review" if verdict else None,
            "review_url": None,
            "fetched_at": self.now,
            "attempted_at": self.now,
            "failures": 0,
        }
        return self.card(key, step, pr_repo=REPO, pr_number=number, **cols)

    def _job(self, key, status, ago) -> dict:
        at = self.now - ago
        return {
            "id": uid(f"job:{key}"),
            "status": status,
            "title": f"Job for the {key}",
            "kind": "code_task",
            "agent": "claude",
            "model": "sonnet",
            "profile": "change",
            "requested_by": "console",
            "params": {},
            "meta": {},
            "created_at": at,
            "started_at": at,
            "finished_at": at if status == "failed" else None,
        }

    def worked(self, key, step=None, *, status, ago=HOUR, **cols) -> str:
        """A card whose job is in `status`."""
        job = self._job(key, status, ago)
        self.chains[uid(key)] = [job]
        if status in ("running", "queued"):
            self.working.append(job)
        return self.card(key, step, ago=ago, status="approved", job_id=job["id"], **cols)

    def answer(self, key, step=None, **cols) -> str:
        return self.worked(key, step, status="failed", **cols)

    def asking(self, key, step=None, question="Merge or squash?", choices=()) -> str:
        card_id = self.worked(key, step, status="needs_input")
        self.questions[str(uid(f"job:{key}"))] = {"question": question, "choices": list(choices)}
        return card_id

    def hand(self, key, step=None, **cols) -> str:
        return self.card(key, step, title="Hand steps", **cols)

    def plan(self, key, step=None, *, active=True, **cols) -> str:
        self.states[uid(key)] = {"plan_active": active}
        return self.card(key, step, plan_id=uid(f"plan:{key}"), **cols)

    def loose_job(self, key, *, status="needs_approval", ago=HOUR) -> str:
        job = self._job(key, status, ago)
        self.active.append(job)
        if status in ("running", "queued"):
            self.working.append(job)
        return f"job:{job['id']}"

    async def listed(self, slug) -> list[dict]:
        rows = await projects.list_projects()
        [found] = [p for p in rows if p["slug"] == slug]
        return jsonable_encoder(found["waits"])

    async def one(self, slug) -> dict:
        return jsonable_encoder(await projects.get_project(slug))

    async def mapped(self, slug) -> dict:
        return jsonable_encoder(await projects.get_map(slug))

    async def everywhere(self, slug) -> tuple[list, list, list]:
        """The project's `waits` from the list, the project and the map answers."""
        return (
            await self.listed(slug),
            (await self.one(slug))["waits"],
            (await self.mapped(slug))["waits"],
        )
