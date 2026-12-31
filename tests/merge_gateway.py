"""The gateway as `board.merging` sees it over HTTP: pull requests, merge, revert and deploys."""

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta

import httpx

from app import http_client
from app.config import settings

URL = "http://gateway.test"
MERGE_SHA = "c" * 40
BODY = """## Summary
- Waters the beds at dawn.
- Skips a day after rain.

## Test plan
- Open the garden page.

## Review
Verdict: approve
Reviewer: review-light

Kind: fix
"""
_PULL = re.compile(r"/github/repos/([^/]+/[^/]+)/pulls/(\d+)(/merge|/revert)?$")
_REPO = re.compile(r"/github/repos/([^/]+/[^/]+)/(ci|deploys)$")


def now() -> str:
    return datetime.now(UTC).isoformat()


class Gateway:
    """Set `on_merge`, `on_revert`, `deploy` or `down`; read back `calls`."""

    def __init__(self, monkeypatch) -> None:
        self.pulls: dict[tuple[str, int], dict] = {}
        self.runs: dict[str, dict] = {}
        self.calls: list[tuple[str, str, dict, dict | None]] = []
        self.on_merge: object = "ok"
        self.merged_anyway = False
        self.on_revert: object = "ok"
        self.down = False
        self.hang_deploys = False
        self.deploy: dict | None = {
            "by_itself": True,
            "minutes": 3,
            "state": "none",
            "at": None,
            "url": None,
        }
        self.before_merge = None
        monkeypatch.setattr(settings, "gateway_url", URL)
        monkeypatch.setattr(settings, "gateway_api_key", "gw-key")
        client = httpx.AsyncClient(transport=httpx.MockTransport(self._handle))
        monkeypatch.setattr(http_client, "_client", client)

    def open(self, repo: str, number: int, *, head: str, title: str, **fields) -> dict:
        pull = {
            "number": number,
            "title": title,
            "state": "open",
            "body": BODY,
            "author": "someone",
            "head": f"feature/{number}",
            "head_sha": head,
            "base": "main",
            "draft": False,
            "mergeable": True,
            "merge_commit_sha": None,
            "additions": 40,
            "deletions": 3,
            "changed_files": 2,
            "merged": False,
            "merged_at": None,
            "created_at": (datetime.now(UTC) - timedelta(hours=2)).isoformat(),
            "url": f"https://github.com/{repo}/pull/{number}",
            "node_id": f"PR_{number}",
        } | fields
        self.pulls[(repo.lower(), number)] = pull
        self.ci(head, "success", ("tests", "success"), ("lint", "success"))
        return pull

    def ci(self, sha: str, state: str, *runs: tuple[str, str | None]) -> None:
        self.runs[sha] = {
            "state": state,
            "runs": [
                {"name": name, "status": "completed", "conclusion": end, "url": f"{URL}/run"}
                for name, end in runs
            ],
        }

    def merge_it(self, repo: str, number: int) -> None:
        self.pulls[(repo.lower(), number)] |= {
            "state": "closed",
            "merged": True,
            "merged_at": now(),
            "merge_commit_sha": MERGE_SHA,
        }

    def made(self, method: str, end: str) -> list[tuple[str, dict, dict | None]]:
        return [(p, q, b) for m, p, q, b in self.calls if m == method and p.endswith(end)]

    @property
    def merges(self) -> list:
        return self.made("PUT", "/merge")

    @property
    def reverts(self) -> list:
        return self.made("POST", "/revert")

    @property
    def asked_deploys(self) -> list:
        return self.made("GET", "/deploys")

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        assert request.headers.get("X-API-Key") == "gw-key"
        path, method = request.url.path, request.method
        sent = json.loads(request.content) if request.content else None
        query = dict(request.url.params)
        self.calls.append((method, path, query, sent))
        await asyncio.sleep(0)
        if self.down:
            raise httpx.ConnectError("unreachable", request=request)
        if found := _REPO.search(path):
            if found[2] == "ci":
                return httpx.Response(200, json=self.runs.get(query["sha"], {"state": "none"}))
            if self.hang_deploys:
                await asyncio.sleep(3600)
            if self.deploy is None:
                return httpx.Response(502, json={"detail": "GitHub API error"})
            return httpx.Response(200, json=self.deploy)
        found = _PULL.search(path)
        assert found, f"unexpected gateway call {method} {path}"
        repo, number, action = found[1], int(found[2]), found[3]
        pull = self.pulls.get((repo.lower(), number))
        if pull is None:
            return httpx.Response(404, json={"detail": "Not Found"})
        if action == "/merge" and method == "PUT":
            return await self._merge(request, repo, number, sent)
        if action == "/revert" and method == "POST":
            return await self._revert(request, repo, pull, sent)
        assert method == "GET" and action is None, f"unexpected gateway call {method} {path}"
        return httpx.Response(200, json=dict(pull))

    async def _merge(self, request, repo: str, number: int, sent) -> httpx.Response:
        await asyncio.sleep(0.02)
        if self.before_merge:
            await self.before_merge()
        pull = self.pulls[(repo.lower(), number)]
        outcome = self.on_merge
        if isinstance(outcome, str) and outcome.startswith("refuse:"):
            return httpx.Response(409, json={"detail": outcome.removeprefix("refuse:")})
        if pull["merged"]:
            return httpx.Response(409, json={"detail": "Pull Request is not mergeable"})
        sha = (sent or {}).get("sha")
        if sha and sha != pull["head_sha"]:
            return httpx.Response(409, json={"detail": "Head branch was modified."})
        if outcome == "ok" or self.merged_anyway:
            self.merge_it(repo, number)
        if outcome == "ok":
            return httpx.Response(200, json={"merged": True, "sha": MERGE_SHA, "url": pull["url"]})
        if outcome == "dark":
            self.down = True
            raise httpx.ReadTimeout("timed out", request=request)
        if isinstance(outcome, int):
            return httpx.Response(outcome, json={"detail": "GitHub API error"})
        raise outcome("no answer", request=request)

    async def _revert(self, request, repo: str, pull: dict, sent) -> httpx.Response:
        await asyncio.sleep(0.02)
        outcome = self.on_revert
        if isinstance(outcome, str) and outcome.startswith("refuse:"):
            return httpx.Response(409, json={"detail": outcome.removeprefix("refuse:")})
        if isinstance(outcome, int):
            return httpx.Response(outcome, json={"detail": "GitHub API error"})
        if outcome != "ok":
            raise outcome("no answer", request=request)
        if not pull["merged"]:
            return httpx.Response(409, json={"detail": "not merged"})
        number = max(n for _, n in self.pulls) + 1
        title = (sent or {}).get("title") or f'Revert "{pull["title"]}"'
        made = self.open(repo, number, head="e" * 40, title=title, body=(sent or {}).get("body"))
        return httpx.Response(
            201,
            json={"number": number, "url": made["url"], "title": title, "head_sha": "e" * 40},
        )
