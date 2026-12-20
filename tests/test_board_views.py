"""Board views against the console's card schemas.

tests/fixtures/card_schemas.json holds the NeedsYouWidget, ProjectsWidget and PullRequestWidget
entries of sazed-frontend's src/cards/card-schemas.json at origin/main c6c9fae (2026-12-02),
and CalendarWidget at cf482ee (2026-12-03), the contract the gateway's MCP cards are tested
against. Refresh it by copying those four keys.
"""

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.agent.ui_blocks import build_ui_block
from app.board import service, views
from app.board import tools as board_tools
from tests.tool_ctx import CHAT_CTX

SCHEMAS = json.loads((Path(__file__).parent / "fixtures" / "card_schemas.json").read_text())

_TYPES = {
    "null": lambda v: v is None,
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "number": lambda v: isinstance(v, int | float) and not isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}


def problems(value, schema, path="$"):
    """The JSON Schema subset card-schemas.json uses: type, enum, minimum, anyOf, required,
    properties, additionalProperties and items."""
    if "anyOf" in schema:
        if all(problems(value, branch, path) for branch in schema["anyOf"]):
            return [f"{path}: matches no anyOf branch"]
        return []
    kinds = schema.get("type")
    if kinds is not None:
        kinds = kinds if isinstance(kinds, list) else [kinds]
        if not any(_TYPES[k](value) for k in kinds):
            return [f"{path}: {type(value).__name__} is not {kinds}"]
    out = []
    if "enum" in schema and value not in schema["enum"]:
        out.append(f"{path}: {value!r} not in {schema['enum']}")
    if "minimum" in schema and value < schema["minimum"]:
        out.append(f"{path}: {value!r} is below {schema['minimum']}")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        out += [f"{path}: missing {k}" for k in schema.get("required", []) if k not in value]
        for key, item in value.items():
            if key in props:
                out += problems(item, props[key], f"{path}.{key}")
            elif isinstance(schema.get("additionalProperties"), dict):
                out += problems(item, schema["additionalProperties"], f"{path}.{key}")
    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            out += problems(item, schema["items"], f"{path}[{i}]")
    return out


def valid(widget, value):
    assert problems(value, SCHEMAS[widget]) == []


def test_the_validator_catches_a_wrong_shape():
    assert problems({"needs": [{"id": 1}], "working": []}, SCHEMAS["NeedsYouWidget"])


NOW = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)
PR = {
    "repo": "pryce/sazed",
    "number": 228,
    "url": "https://github.com/pryce/sazed/pull/228",
    "state": "open",
    "checks": {
        "state": "success",
        "passed": 3,
        "total": 3,
        "runs": [{"name": f"r{i}", "conclusion": "success"} for i in range(25)],
    },
    "review": {"verdict": "approve", "source": "job", "url": "http://evil.example"},
    "additions": 10,
    "deletions": 2,
    "merged_at": None,
    "fetched_at": NOW,
}


def need(i, question=None):
    return {
        "id": f"item:{uuid.UUID(int=i)}",
        "kind": "item",
        "title": f"Card {i}",
        "repo": "sazed",
        "next": "Ready to merge",
        "question": question,
        "stage": "needs_me",
        "job_id": None,
        "job_status": None,
        "updated_at": NOW,
        "pr": PR,
    }


def command_data(needs=3, working=2, text=10):
    return {
        "needs": [need(i, "x" * text if text > 1000 else None) for i in range(needs)]
        + [need(99, "Which repo? " + "q" * text)],
        "working": [
            {"kind": "job", "title": f"job {i}", "elapsed_s": 12.5, "tools": 4, "steps": ["a"]}
            for i in range(working)
        ],
        "done": {"succeeded": 4, "failed": 1, "window_hours": 24},
        "sessions": [{"id": "s"}, {"id": "t"}],
        "plans_to_approve": [],
    }


def test_command_view_matches_the_needs_you_card():
    out = views.command_view(views.jsonable(command_data()))
    valid("NeedsYouWidget", out)
    assert out["needs"][0]["question"].startswith("Which repo?")
    assert out["needs_total"] == 4
    assert out["session_count"] == 2
    assert out["needs"][1]["updated_at"] == "2026-12-02T15:00:00+00:00"
    assert out["needs"][1]["pr"]["checks"] == {"state": "success", "passed": 3, "total": 3}


def live_session(i, question=None, card=None):
    return {
        "session_id": f"{i:08d}-aaaa-bbbb-cccc-dddddddddddd",
        "role": "main",
        "host": "desk",
        "cwd": "/repos/sazed",
        "repo": "sazed",
        "branch": f"feature/b{i}",
        "started_at": NOW,
        "last_heard_at": datetime(2026, 12, 2, 14, i, tzinfo=UTC),
        "ended_at": None,
        "state": "running",
        "status": "running",
        "doing": f"Editing views {i}",
        "doing_source": "hook",
        "doing_at": NOW,
        "question": question,
        "link": {"status": "branch", "card_id": None, "candidates": []},
        "card": card,
        "project": None,
        "pr": None,
        "agents": [{"steps": ["bulky"]}],
    }


def test_command_view_lists_each_live_session_for_chat():
    data = command_data()
    data["sessions"] = [
        live_session(1),
        live_session(
            2,
            question={"text": "Which repo?", "agent_id": None, "asked_at": NOW},
            card={"id": "c-1", "title": "See sessions", "stage": "doing", "next": "x"},
        ),
    ]
    out = views.command_view(views.jsonable(data))
    assert out["session_count"] == 2
    assert out["sessions"][0] == {
        "id": "00000002",
        "status": "running",
        "doing": "Editing views 2",
        "repo": "sazed",
        "branch": "feature/b2",
        "host": "desk",
        "last_heard_at": "2026-12-02T14:02:00+00:00",
        "card": {"id": "c-1", "title": "See sessions"},
        "question": {"text": "Which repo?", "asked_at": "2026-12-02T15:00:00+00:00"},
    }
    assert out["sessions"][1]["card"] is None
    assert out["sessions"][1]["question"] is None
    valid("NeedsYouWidget", out)


def test_command_view_keeps_the_ten_newest_sessions():
    data = command_data()
    data["sessions"] = [live_session(i) for i in range(15)]
    out = views.command_view(views.jsonable(data))
    assert out["session_count"] == 15
    assert [s["id"] for s in out["sessions"]] == [f"{i:08d}" for i in range(14, 4, -1)]


def test_command_view_puts_a_session_never_heard_from_last():
    data = command_data()
    silent = live_session(9)
    silent["last_heard_at"] = None
    data["sessions"] = [silent, live_session(1), live_session(2)]
    out = views.command_view(views.jsonable(data))
    assert [s["id"] for s in out["sessions"]] == ["00000002", "00000001", "00000009"]


def test_a_large_board_command_is_size_bounded():
    data = views.jsonable(command_data(needs=200, working=200, text=5000))
    out = views.command_view(data)
    assert views.result_chars(out) <= views.RESULT_CHARS
    assert len(out["needs"]) < 50
    assert out["needs_total"] == 201
    assert out["working_total"] == 200
    assert all(n["question"] for n in out["needs"])
    valid("NeedsYouWidget", out)


def progress():
    return {"done": 1, "in_flight": 1, "needs_me": 0, "next": 1, "total": 3}


def project(i, rank, state="active", text=10):
    bar = {"done": 0.3, "in_flight": 0.3, "needs_me": 0, "next": 0.3}
    return {
        "id": str(uuid.UUID(int=i)),
        "slug": f"p{i}",
        "title": f"Project {i}",
        "summary": "s" * text,
        "state": state,
        "rank": rank,
        "repos": ["sazed"],
        "plan": None,
        "latest_update": None,
        "latest_update_at": None,
        "updated_at": NOW,
        "headline": "Step 2 of 3",
        "progress": progress(),
        "bar": bar,
        "steps_done": 1,
        "steps_total": 3,
        "current": {"id": "w1", "title": "Step", "status": "next"},
        "workstreams": [
            {
                "id": f"w{j}",
                "title": "Step",
                "summary": "w" * text,
                "position": j,
                "state": "open",
                "status": "next",
                "depends_on": [],
                "progress": progress(),
                "bar": bar,
            }
            for j in range(3)
        ],
    }


@pytest.mark.parametrize("detail", ["summary", "full"])
def test_projects_view_matches_the_projects_card(detail):
    projects = views.jsonable([project(1, 1), project(2, None, "paused")])
    out = views.projects_view(projects, detail)
    valid("ProjectsWidget", out)
    assert "truncated" not in out
    if detail == "summary":
        assert set(out["projects"][0]) == {
            "slug",
            "title",
            "state",
            "tier",
            "last_activity_at",
            "rank",
            "headline",
            "latest_update",
            "steps",
        }


def test_a_large_full_project_list_is_size_bounded_and_keeps_the_top_ranks_whole():
    projects = views.jsonable(
        [project(i, rank=40 - i, text=2000) for i in range(40)]
        + [project(99, rank=None, state="paused")]
    )
    out = views.projects_view(projects, "full")
    assert views.result_chars(out) <= views.RESULT_CHARS
    assert "shortened" in out["truncated"]
    whole = [p["rank"] for p in out["projects"] if "workstreams" in p]
    briefs = [p["rank"] for p in out["projects"] if "steps" in p and p["state"] == "active"]
    assert whole and briefs and max(whole) < min(briefs)
    valid("ProjectsWidget", out)


def card(text=10, history=1):
    return {
        "id": f"item:{uuid.UUID(int=5)}",
        "title": "Ship it",
        "next": "Ready to merge",
        "repo": "sazed",
        "job_id": None,
        "job_status": None,
        "stage": "needs_me",
        "summary": "s" * text,
        "history": [{"event": "e", "at": NOW, "note": "n" * 50}] * history,
        "pr": PR,
        "pr_url": "https://github.com/pryce/sazed/pull/228",
    }


def test_card_view_matches_the_pull_request_card():
    out = views.card_view(views.jsonable(card()))
    valid("PullRequestWidget", out)
    assert len(out["pr"]["checks"]["runs"]) == 20
    assert out["pr"]["checks"]["runs_omitted"] == 5
    assert out["pr"]["review"]["url"] == ""
    assert out["summary"] == "s" * 10


def test_a_huge_card_is_cut_to_fit():
    out = views.card_view(views.jsonable(card(text=200_000, history=5000)))
    assert views.result_chars(out) <= views.RESULT_CHARS
    assert out["history_omitted"] > 0
    valid("PullRequestWidget", out)


def test_a_huge_plan_drops_section_text_then_cuts_its_body():
    body = "word " * 40_000
    plan = {"slug": "p", "body": body, "sections": [{"id": "a", "text": body, "cards": []}]}
    out = views.plan_view(plan)
    assert views.result_chars(out) <= views.RESULT_CHARS
    assert "text" not in out["sections"][0]
    assert out["body"].endswith("…")
    assert "truncated" in out
    small = {"slug": "p", "body": "hi", "sections": []}
    assert views.plan_view(small) == small


def test_list_view_filters_by_stage():
    board = {
        "counts": {"next": 1, "doing": 1},
        "cards": [{"id": "a", "stage": "next", "extra": 1}, {"id": "b", "stage": "doing"}],
    }
    out = views.list_view(board, "doing")
    assert out["counts"] == board["counts"]
    assert [c["id"] for c in out["cards"]] == ["b"]
    assert "extra" not in out["cards"][0]


@pytest.mark.parametrize(
    ("tool", "result", "widget"),
    [
        (
            "board_command",
            lambda: views.command_view(views.jsonable(command_data())),
            "NeedsYouWidget",
        ),
        (
            "board_projects",
            lambda: views.projects_view(views.jsonable([project(1, 1)]), "summary"),
            "ProjectsWidget",
        ),
        ("board_card", lambda: views.card_view(views.jsonable(card())), "PullRequestWidget"),
    ],
)
def test_chat_cards_carry_the_view(tool, result, widget):
    content = f'<untrusted_data source="{tool}">\n{json.dumps(result())}\n</untrusted_data>'
    block = build_ui_block(tool, {}, content)
    assert block["component"] == widget
    valid(widget, block["props"])


async def test_board_command_tool_reads_in_process(monkeypatch):
    async def summary():
        return command_data()

    monkeypatch.setattr(board_tools.command, "summary", summary)
    out = json.loads(await board_tools.handle("board_command", {}))
    valid("NeedsYouWidget", out)


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("board_card", {"card_id": "nope"}),
        ("board_card", {"card_id": "item:not-a-uuid"}),
        ("board_list", {"stage": "later"}),
        ("board_list", {"view": "trash"}),
        ("board_projects", {"detail": "huge"}),
        ("plan_read", {"slug": "../x"}),
        ("plan_list", {"state": "open"}),
    ],
)
async def test_bad_arguments_are_errors_not_exceptions(name, args):
    assert (await board_tools.handle(name, args)).startswith("Error")


async def test_a_missing_plan_is_an_error(monkeypatch):
    async def get_plan(slug, version):
        raise board_tools.plans.PlanError(f"no plan {slug!r}")

    monkeypatch.setattr(board_tools.plans, "read_plan", get_plan)
    assert await board_tools.handle("plan_read", {"slug": "gone"}) == "Error: no plan 'gone'"


def board_card(i, text=2000):
    return {
        "id": f"item:{uuid.UUID(int=i)}",
        "kind": "item",
        "title": "t" * text,
        "stage": "inbox",
        "rank": i,
        "next": "n" * text,
        "repo": "sazed",
        "pr_url": None,
        "ci_state": None,
        "summary": "s" * text,
        "actions": [{"name": "approve"}] * 5,
        "updated_at": NOW,
    }


def big_plan(sections=30, cards=40):
    return {
        "slug": "p21",
        "title": "Plan",
        "body": "word " * 20_000,
        "preamble": "pre " * 5_000,
        "sections": [
            {
                "id": f"s{i}",
                "title": f"Section {i}",
                "level": 2,
                "text": "word " * 500,
                "cards": [board_card(i * 100 + j, text=300) for j in range(cards)],
            }
            for i in range(sections)
        ],
        "unlinked_cards": [board_card(9000 + j, text=300) for j in range(cards)],
    }


def test_a_plan_with_many_cards_is_bounded_and_keeps_card_briefs():
    out = views.plan_view(views.jsonable(big_plan()))
    assert views.result_chars(out) <= views.RESULT_CHARS
    first = out["sections"][0]
    assert set(first["cards"][0]) == {"id", "title", "stage"}
    assert first["cards_omitted"] == 40 - len(first["cards"])
    assert "text" not in first
    assert "truncated" in out


def test_a_large_board_list_is_bounded_with_an_omitted_count():
    board = views.jsonable({"counts": {"inbox": 400}, "cards": [board_card(i) for i in range(400)]})
    out = views.list_view(board, None)
    assert views.result_chars(out) <= views.RESULT_CHARS
    assert len(out["cards"]) + out["cards_omitted"] == 400
    assert len(out["cards"][0]["title"]) <= 300


def test_a_large_closed_backlog_view_is_bounded():
    items = [
        {"id": uuid.UUID(int=i), "title": "t" * 500, "status": "done", "note": "n" * 3000}
        for i in range(500)
    ]
    out = views.backlog_list_view(views.jsonable(items))
    assert views.result_chars(out) <= views.RESULT_CHARS
    assert len(out["cards"]) + out["cards_omitted"] == 500
    assert len(out["cards"][0]["note"]) <= 300


def test_a_long_plan_list_is_bounded():
    plans = [{"slug": f"p{i}", "title": "t" * 400, "last_reason": "r" * 400} for i in range(300)]
    out = views.plan_list_view(plans)
    assert views.result_chars(out) <= views.RESULT_CHARS
    assert len(out["plans"]) + out["plans_omitted"] == 300


@pytest.fixture
def huge(monkeypatch):
    from app.agent import tools as agent_tools
    from app.notes import tools as notes_tools

    big_board = [board_card(i) for i in range(400)]

    async def summary():
        return command_data(needs=200, working=200, text=5000)

    async def list_projects(include_closed=False):
        return [project(i, rank=i + 1, text=2000) for i in range(150)]

    async def list_items(type_, view, limit):
        return [
            {"id": uuid.UUID(int=i), "title": "t" * 500, "status": view, "note": "n" * 3000}
            for i in range(limit)
        ]

    async def board():
        return service.board(big_board)

    async def one_card(card_id):
        return card(text=200_000, history=5000)

    async def list_plans(project=None, state=None):
        return [{"slug": f"p{i}", "title": "t" * 400, "last_reason": "r" * 400} for i in range(300)]

    async def get_plan(slug, version=None):
        return big_plan()

    topics = {f"Topic {i} " + "x" * 300: i for i in range(500)}

    async def note_topics():
        return topics, 0

    async def list_notes(**kwargs):
        note = {
            "path": "notes/" + "p" * 1000,
            "title": "t" * 2000,
            "topic": "Thor Pro",
            "excerpt": "e" * 5000,
            "match": "m" * 5000,
        }
        return {"notes": [note] * 50, "total": 5000}

    async def read_note(path):
        text = "😀" * 30_000 if path == "notes/emoji.md" else "y" * 500_000
        return {"path": path, "title": "t" * 5000, "text": text}

    monkeypatch.setattr(board_tools.command, "summary", summary)
    monkeypatch.setattr(board_tools.projects, "list_projects", list_projects)
    monkeypatch.setattr(board_tools.backlog, "list_items", list_items)
    monkeypatch.setattr(board_tools.projects, "board", board)
    monkeypatch.setattr(board_tools.service, "card", one_card)
    monkeypatch.setattr(board_tools.plans, "list_plans", list_plans)
    monkeypatch.setattr(board_tools.plans, "read_plan", get_plan)
    monkeypatch.setattr(notes_tools.client, "topics", note_topics)
    monkeypatch.setattr(notes_tools.client, "list_notes", list_notes)
    monkeypatch.setattr(notes_tools.client, "read_note", read_note)
    return agent_tools


# Every new tool on a huge board, plan and note set; the wrapper adds well under 200 characters.
@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("board_command", {}),
        ("board_projects", {}),
        ("board_projects", {"detail": "full"}),
        ("board_list", {}),
        ("board_list", {"view": "done"}),
        ("board_card", {"card_id": f"item:{uuid.UUID(int=5)}"}),
        ("plan_list", {}),
        ("plan_read", {"slug": "p21"}),
        ("notes_topics", {}),
        ("notes_list", {}),
        ("notes_search", {"query": "Topic"}),
        ("notes_read", {"path": "notes/a.md"}),
        ("notes_read", {"path": "notes/emoji.md"}),
        ("notes_list", {"topic": "nothing"}),
    ],
)
async def test_every_new_tool_stays_under_the_result_bound(huge, name, args):
    result = await huge.execute_tool(name, args, CHAT_CTX)
    assert result.content.startswith(f'<untrusted_data source="{name}">')
    assert len(result.content) <= views.RESULT_CHARS + 200
