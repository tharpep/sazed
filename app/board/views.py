"""Board and plan reads shaped for a chat tool result: reordered, trimmed and size-bounded.

Every function here takes the JSON form of a REST answer (`jsonable`).
"""

import json
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from fastapi.encoders import jsonable_encoder

# The gateway bounds a card result at 100,000 characters counting both copies MCP sends; chat
# sends one copy, so the same cut point is half that.
RESULT_CHARS = 50_000

# Text the Needs you card draws, cut to these lengths; a question keeps up to 5,000 characters
# because the card clamps it behind "Show full question".
_NEED_TEXT = {"title": 300, "next": 300, "repo": 200, "task": 200, "question": 5000}
_NEEDS_MAX = 50
_SESSIONS_MAX = 10
_SESSION_QUESTION_TEXT = 1000
# The card draws one square per check run.
_PR_RUNS = 20
# The card goes whole when it fits; each later pass cuts harder, and past the last only what the
# card draws is sent.
_CARD_CUTS = (None, (4000, 20), (500, 5))
_CARD_FIELDS = ("id", "title", "next", "repo", "job_id", "job_status", "stage", "question")
_LIST_FIELDS = (
    "id",
    "title",
    "stage",
    "rank",
    "next",
    "repo",
    "pr_url",
    "ci_state",
    "tier",
    "ready",
)
_BACKLOG_FIELDS = ("title", "status", "note", "workstream_id")
# Chat keeps every tool result in the session's history, so list reads are capped where the
# gateway's MCP tools sent everything once.
LIST_MAX = 100
_ROW_TEXT = 300
_PLAN_CARD_FIELDS = ("id", "title", "stage")
_PLAN_CARD_TEXT = 150
_WAIT_FIELDS = ("kind", "card_id", "title", "text")
_WAITS_MAX = 10
_PLAN_BODY_MIN = 10_000
_MAP_PROBLEMS = 20


class _MapCut(NamedTuple):
    cards: int
    note: int
    sub: int
    title: int
    extras: bool
    labels: bool
    edges: bool


_MAP_CUTS = (
    _MapCut(5, 300, 80, 150, True, True, True),
    _MapCut(3, 150, 80, 100, True, True, True),
    _MapCut(2, 80, 80, 60, False, True, True),
    _MapCut(1, 0, 40, 40, False, False, True),
    _MapCut(1, 0, 0, 30, False, False, False),
    _MapCut(0, 0, 0, 20, False, False, False),
)
_MAP_PARTS = ("lanes", "stops", "edges", "problems")


def jsonable(value: Any) -> Any:
    """A service answer as the REST route would send it: datetimes and UUIDs as strings."""
    return jsonable_encoder(value)


def dumps(out: Any) -> str:
    return json.dumps(out, separators=(",", ":"), default=str)


def result_chars(out: Any) -> int:
    return len(dumps(out))


def _bounded_rows(out: dict[str, Any], key: str) -> dict[str, Any]:
    """`out[key]` cut to LIST_MAX rows, then to as many as fit, with `<key>_omitted`."""
    rows = out[key]
    total = len(rows)
    out[key] = rows[:LIST_MAX]
    while result_chars(out) > RESULT_CHARS and out[key]:
        out[key].pop()
    if len(out[key]) < total:
        out[f"{key}_omitted"] = total - len(out[key])
    return out


def _cut(value: Any, limit: int) -> Any:
    """A string over limit cut at its last word break, ending with an ellipsis."""
    if not isinstance(value, str) or len(value) <= limit:
        return value
    head = value[: limit - 1]
    space = max(head.rfind(" "), head.rfind("\n"))
    if space > limit // 2:
        head = head[:space]
    return head.rstrip() + "…"


def _text(value: Any, limit: int) -> str | None:
    return _cut(value, limit) if isinstance(value, str) else None


def _num(value: Any) -> int | float | None:
    return value if isinstance(value, int | float) and not isinstance(value, bool) else None


def _github_link(url: Any) -> str:
    """The url when it is https on github.com, else "" so the card draws no link."""
    if not isinstance(url, str):
        return ""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return ""
    ok = parts.scheme == "https" and parts.hostname == "github.com"
    return url if ok and not (parts.username or parts.password or port) else ""


def _pr_view(pr: Any, runs: bool) -> dict[str, Any] | None:
    """The PR fields the cards read, each checked for type and cut; None without a repo and
    number, which both cards require. runs adds what only the Pull request card reads."""
    if not isinstance(pr, dict):
        return None
    repo, number = _text(pr.get("repo"), 200), _num(pr.get("number"))
    if repo is None or number is None:
        return None
    checks, review = pr.get("checks"), pr.get("review")
    out: dict[str, Any] = {
        "repo": repo,
        "number": number,
        "url": _github_link(pr.get("url")),
        "state": _text(pr.get("state"), 50) or "",
        "additions": _num(pr.get("additions")),
        "deletions": _num(pr.get("deletions")),
        # The cards read these keys even when null, so they are always sent.
        "checks": None,
        "review": None,
    }
    if isinstance(checks, dict):
        out["checks"] = {
            "state": _text(checks.get("state"), 50) or "",
            "passed": _num(checks.get("passed")) or 0,
            "total": _num(checks.get("total")) or 0,
        }
        if runs:
            all_runs = [r for r in checks.get("runs") or [] if isinstance(r, dict)]
            out["checks"]["runs"] = [
                {
                    "name": _text(r.get("name"), 200) or "",
                    "conclusion": _text(r.get("conclusion"), 50),
                }
                for r in all_runs[:_PR_RUNS]
            ]
            if len(all_runs) > _PR_RUNS:
                out["checks"]["runs_omitted"] = len(all_runs) - _PR_RUNS
    if isinstance(review, dict):
        out["review"] = {"verdict": _text(review.get("verdict"), 50) or ""}
        if runs:
            out["review"]["source"] = _text(review.get("source"), 300)
            out["review"]["url"] = _github_link(review.get("url"))
    if runs:
        out["merged_at"] = _text(pr.get("merged_at"), 50)
        out["fetched_at"] = _text(pr.get("fetched_at"), 50)
    return out


def _clip(value: Any, text: int, rows: int) -> Any:
    """Every string cut to `text` characters and every list to `rows` items; a dict says how many
    items a cut list left out as <key>_omitted."""
    if isinstance(value, str):
        return _cut(value, text)
    if isinstance(value, list):
        return [_clip(v, text, rows) for v in value[:rows]]
    if isinstance(value, dict):
        out = {}
        for key, v in value.items():
            key = _cut(str(key), 100)
            out[key] = _clip(v, text, rows)
            if isinstance(v, list) and len(v) > rows:
                out[f"{key}_omitted"] = len(v) - rows
        return out
    return value


def _need_view(item: dict) -> dict[str, Any]:
    out = {
        "id": _text(item.get("id"), 200) or "",
        "kind": _text(item.get("kind"), 50) or "",
        "title": _text(item.get("title"), _NEED_TEXT["title"]) or "",
        "repo": _text(item.get("repo"), _NEED_TEXT["repo"]),
        "next": _text(item.get("next"), _NEED_TEXT["next"]) or "",
        "question": _text(item.get("question"), _NEED_TEXT["question"]),
    }
    for key in ("stage", "task", "job_id", "job_status", "updated_at"):
        if isinstance(item.get(key), str):
            out[key] = _cut(item[key], _NEED_TEXT.get(key, 200))
    pr = _pr_view(item.get("pr"), runs=False)
    if pr:
        out["pr"] = pr
    return out


def _session_view(s: dict[str, Any]) -> dict[str, Any]:
    card = s.get("card") if isinstance(s.get("card"), dict) else None
    question = s.get("question") if isinstance(s.get("question"), dict) else None
    return {
        "id": (_text(s.get("session_id"), 100) or "")[:8],
        "status": _text(s.get("status"), 50),
        "doing": _text(s.get("doing"), _ROW_TEXT),
        "repo": _text(s.get("repo"), 200),
        "branch": _text(s.get("branch"), 200),
        "host": _text(s.get("host"), 100),
        "last_heard_at": _text(s.get("last_heard_at"), 50),
        "card": (
            {"id": _text(card.get("id"), 100), "title": _text(card.get("title"), _ROW_TEXT)}
            if card
            else None
        ),
        "question": (
            {
                "text": _text(question.get("text"), _SESSION_QUESTION_TEXT),
                "asked_at": _text(question.get("asked_at"), 50),
            }
            if question
            else None
        ),
    }


def command_view(data: dict[str, Any]) -> dict[str, Any]:
    """The Needs you card: questions first, at most 50 needs, 50 running rows and 10 sessions."""
    needs = [n for n in data.get("needs") or [] if isinstance(n, dict)]
    ordered = [n for n in needs if n.get("question")] + [n for n in needs if not n.get("question")]
    working = [w for w in data.get("working") or [] if isinstance(w, dict)]
    done = data.get("done") if isinstance(data.get("done"), dict) else {}
    sessions = data.get("sessions") if isinstance(data.get("sessions"), list) else []
    live = sorted(
        (s for s in sessions if isinstance(s, dict)),
        key=lambda s: str(s.get("last_heard_at") or ""),
        reverse=True,
    )
    out = {
        "needs": [_need_view(n) for n in ordered[:_NEEDS_MAX]],
        "needs_total": len(needs),
        "working": [
            {
                "kind": _text(w.get("kind"), 50) or "",
                "title": _text(w.get("title"), _NEED_TEXT["title"]) or "",
                "elapsed_s": _num(w.get("elapsed_s")) or 0,
                "tools": _num(w.get("tools")),
            }
            for w in working[:_NEEDS_MAX]
        ],
        "working_total": len(working),
        "done": {
            "succeeded": _num(done.get("succeeded")) or 0,
            "failed": _num(done.get("failed")) or 0,
            "window_hours": _num(done.get("window_hours")),
        },
        "session_count": len(sessions),
        "sessions": [_session_view(s) for s in live[:_SESSIONS_MAX]],
        # Sazed has no console address of its own; the chat card is already in the console.
        "open_url": None,
    }
    while result_chars(out) > RESULT_CHARS and (out["needs"] or out["working"]):
        out["needs" if out["needs"] else "working"].pop()
    return out


def _step_brief(step: dict, cards: bool) -> dict[str, Any]:
    out = {k: step.get(k) for k in ("id", "title", "position", "status")}
    out["progress"] = step.get("progress")
    if cards:
        out["cards"] = [
            {k: card.get(k) for k in ("id", "title", "stage", "rank")}
            for card in step.get("cards", [])
        ]
    return out


def project_brief(project: dict, cards: bool) -> dict[str, Any]:
    out = {
        k: project.get(k)
        for k in (
            "slug",
            "title",
            "state",
            "tier",
            "last_activity_at",
            "rank",
            "headline",
            "latest_update",
        )
    }
    if "lines" in project:
        out["lines"] = project["lines"]
    if "waits" in project:
        out["waits"] = [
            {k: _cut(w.get(k), _PLAN_CARD_TEXT) for k in _WAIT_FIELDS}
            for w in project["waits"][:_WAITS_MAX]
        ]
        out["waits_omitted"] = len(project["waits"]) - len(out["waits"])
    out["steps"] = [_step_brief(step, cards) for step in project.get("workstreams", [])]
    return out


def _bounded_full_list(projects: list[dict]) -> dict[str, Any]:
    """Every project in full while the result fits; past that, full detail for the top-ranked
    active projects and the brief for the rest."""
    if result_chars({"projects": projects}) <= RESULT_CHARS:
        return {"projects": projects}
    shown = [project_brief(p, cards=False) for p in projects]
    by_rank = sorted(
        (i for i, p in enumerate(projects) if p.get("state") == "active"),
        key=lambda i: (projects[i].get("rank") is None, projects[i].get("rank") or 0),
    )
    for i in by_rank:
        brief, shown[i] = shown[i], projects[i]
        if result_chars({"projects": shown}) > RESULT_CHARS:
            shown[i] = brief
            break
    shortened = sum("steps" in p for p in shown)
    return {
        "projects": shown,
        "truncated": (
            f"{shortened} of {len(shown)} projects are shortened to the summary to keep this "
            "result small."
        ),
    }


def projects_view(projects: list[dict], detail: str) -> dict[str, Any]:
    """The Projects card: each project's brief, or every project in full while it fits."""
    if detail == "full":
        return _bounded_rows(_bounded_full_list(projects), "projects")
    return _bounded_rows(
        {"projects": [project_brief(p, cards=False) for p in projects]}, "projects"
    )


def _row(row: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {key: _cut(row.get(key), _ROW_TEXT) for key in fields}


def list_view(board: dict[str, Any], stage: str | None) -> dict[str, Any]:
    cards = [c for c in board["cards"] if stage is None or c["stage"] == stage]
    out: dict[str, Any] = {"counts": board["counts"]}
    if stage == "next":
        out["not_ready"] = sum(not c["ready"] for c in cards)
        cards = [c for c in cards if c["ready"]]
    out["cards"] = [_row(card, _LIST_FIELDS) for card in cards]
    return _bounded_rows(out, "cards")


def backlog_list_view(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Closed or parked backlog cards, for the done, dismissed and parked views."""
    cards = [{"id": f"item:{item['id']}", **_row(item, _BACKLOG_FIELDS)} for item in items]
    return _bounded_rows({"cards": cards}, "cards")


def plan_list_view(plans: list[dict[str, Any]]) -> dict[str, Any]:
    return _bounded_rows({"plans": [_clip(p, _ROW_TEXT, LIST_MAX) for p in plans]}, "plans")


def card_view(data: dict[str, Any]) -> dict[str, Any]:
    """The Pull request card: the card whole when it fits, cut harder until it does, and past
    the last cut only what the card draws, plus `truncated`."""
    links: dict[str, Any] = {"pr": _pr_view(data.get("pr"), runs=True), "open_url": None}
    if "pr_url" in data:
        links["pr_url"] = _github_link(data["pr_url"]) or None
    for cut in _CARD_CUTS:
        try:
            out = {**(_clip(data, *cut) if cut else data), **links}
            if result_chars(out) <= RESULT_CHARS:
                return out
        # Nesting too deep to walk or serialise falls through to the card's own fields.
        except (RecursionError, ValueError):
            continue
    out = {key: _text(data.get(key), 300) for key in _CARD_FIELDS}
    return {
        **out,
        "title": out["title"] or "",
        "next": out["next"] or "",
        "stage": out["stage"] or "",
        **links,
        "truncated": "This card is too big to send whole; only what the card draws is here.",
    }


def _plan_cards(cards: Any, rows: int) -> dict[str, Any]:
    cards = cards if isinstance(cards, list) else []
    kept = [{k: _cut(c.get(k), _PLAN_CARD_TEXT) for k in _PLAN_CARD_FIELDS} for c in cards[:rows]]
    return {"cards": kept, "cards_omitted": len(cards) - len(kept)}


def _extras(item: dict[str, Any], named: tuple[str, ...]) -> dict[str, Any]:
    return {k: v for k, v in item.items() if k not in named}


def _plan_map(m: Any, cut: _MapCut) -> Any:
    """A resolved map with every stop kept, its id, lane and status whole. Each pass cuts text and
    cards, then drops extra fields, edge labels and edges, with counts of what went."""
    if not isinstance(m, dict):
        return m
    lanes = []
    for lane in m.get("lanes") or []:
        slim = {"id": lane.get("id"), "name": _cut(lane.get("name"), max(cut.title, 20))}
        if cut.sub and lane.get("sub"):
            slim["sub"] = _cut(lane["sub"], cut.sub)
        lanes.append({**slim, **(_extras(lane, ("id", "name", "sub")) if cut.extras else {})})
    stops = []
    for stop in m.get("stops") or []:
        r = stop.get("resolved") or {}
        kept = [
            {"id": c.get("id"), "title": _cut(c.get("title"), cut.title), "stage": c.get("stage")}
            for c in (r.get("cards") or [])[: cut.cards]
        ]
        slim = {k: stop[k] for k in ("id", "lane", "status") if k in stop}
        slim["title"] = _cut(stop.get("title"), cut.title)
        for key, limit in (("sub", cut.sub), ("note", cut.note)):
            if limit and stop.get(key):
                slim[key] = _cut(stop[key], limit)
        slim["resolved"] = {
            **{k: r[k] for k in ("status", "progress", "by_hand") if k in r},
            "cards": kept,
            "cards_omitted": len(r.get("cards") or []) - len(kept),
        }
        if cut.extras:
            slim.update(
                _extras(stop, ("id", "lane", "title", "sub", "note", "links", "status", "resolved"))
            )
        stops.append(slim)
    edges = m.get("edges") or []
    shown = (
        [
            {k: e[k] for k in ("from", "to", "label") if k in e and (cut.labels or k != "label")}
            | (_extras(e, ("from", "to", "label")) if cut.extras else {})
            for e in edges
        ]
        if cut.edges
        else []
    )
    problems = m.get("problems") or []
    out: dict[str, Any] = {
        "lanes": lanes,
        "stops": stops,
        "edges": shown,
        "edges_omitted": len(edges) - len(shown),
        "problems": problems[:_MAP_PROBLEMS],
        "problems_omitted": max(len(problems) - _MAP_PROBLEMS, 0),
    }
    return {**(_extras(m, _MAP_PARTS) if cut.extras else {}), **out}


def plan_view(data: dict[str, Any]) -> dict[str, Any]:
    """One plan whole when it fits. Otherwise sections lose their text (the body holds it) and
    their cards shrink to id, title and stage, fewer each pass; then the body and preamble are
    cut, and past that trailing sections are dropped. `truncated` says so."""
    if result_chars(data) <= RESULT_CHARS:
        return data
    sections = [s for s in data.get("sections") or [] if isinstance(s, dict)]
    for rows, cut in zip((20, 10, 5, 3, 1, 0), _MAP_CUTS, strict=True):
        unlinked = _plan_cards(data.get("unlinked_cards"), rows)
        out = {
            **data,
            "preamble": _cut(data.get("preamble"), 2000),
            "sections": [
                {
                    **{k: _cut(s.get(k), _ROW_TEXT) for k in ("id", "title", "level")},
                    **_plan_cards(s.get("cards"), rows),
                }
                for s in sections
            ],
            "unlinked_cards": unlinked["cards"],
            "unlinked_cards_omitted": unlinked["cards_omitted"],
            "map": _plan_map(data.get("map"), cut),
        }
        if result_chars(out) - len(out.get("body") or "") < RESULT_CHARS - _PLAN_BODY_MIN:
            break
    overflow = result_chars(out) - RESULT_CHARS + 500
    if overflow > 0 and isinstance(out.get("body"), str):
        out["body"] = _cut(out["body"], max(len(out["body"]) - overflow, 1000))
    total = len(out["sections"])
    while result_chars(out) > RESULT_CHARS and out["sections"]:
        out["sections"].pop()
    for key in ("preamble", "body"):
        if result_chars(out) > RESULT_CHARS and isinstance(out.get(key), str):
            out[key] = _cut(out[key], 200)
    if len(out["sections"]) < total:
        out["sections_omitted"] = total - len(out["sections"])
    out["truncated"] = (
        "This plan is too big to send whole: sections carry no text, their cards are cut to id, "
        "title and stage with a count of the rest, map stops keep their status with fewer notes "
        "and cards and may lose extra fields, edge labels and edges, and the body may end with …"
    )
    return out
