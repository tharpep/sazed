"""Card c0209fa4, slice 2: every tool is classified once; a plain read leaves no row."""

import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml

from app import abilities, db
from app.abilities import Classification, classification, load_classifications
from app.agent import tools
from app.agent.context import ToolContext
from app.policy import Decision
from app.record import store
from tests.test_change_record import RecordingPool

SID = uuid.UUID("dddddddd-dddd-dddd-dddd-dddddddddddd")
CHAT = ToolContext(actor="chat", session_id=str(SID), run_id=None, interactive=True)
ABILITIES_DIR = Path(abilities.__file__).parent
TOOL_NAMES = [t.name for t in tools.TOOLS]


def _write(directory: Path, stem: str, body: str) -> None:
    (directory / f"{stem}.yaml").write_text(body, encoding="utf-8")


def _unclassified(classified: dict[str, Classification]) -> set[str]:
    return set(TOOL_NAMES) - set(classified)


def _stray(classified: dict[str, Classification]) -> set[str]:
    return set(classified) - set(TOOL_NAMES)


def _http(body) -> httpx.Response:
    request = httpx.Request("GET", "https://gateway.local/test")
    return httpx.Response(200, json=body, request=request)


@pytest.fixture
def gateway(monkeypatch):
    send = AsyncMock(return_value=_http({"id": "x"}))
    monkeypatch.setattr(tools, "_send_gateway_request", send)
    monkeypatch.setattr(tools, "get_client", lambda: AsyncMock())
    tools.clear_tool_cache()
    yield send
    tools.clear_tool_cache()


def test_every_tool_is_classified_exactly_once_and_no_name_is_stray():
    """Each name in TOOLS sits in exactly one YAML file, and no file names a tool TOOLS lacks."""
    listed: list[str] = []
    for path in sorted(ABILITIES_DIR.glob("*.yaml")):
        listed += yaml.safe_load(path.read_text(encoding="utf-8"))["tools"]
    assert sorted(listed) == sorted(TOOL_NAMES)
    assert len(listed) == len(set(listed))
    assert _unclassified(abilities.CLASSIFICATIONS) == set()
    assert _stray(abilities.CLASSIFICATIONS) == set()


def test_the_guard_catches_a_tool_left_out_of_every_file(tmp_path):
    """A directory that omits a tool leaves it in the unclassified set, which the guard rejects."""
    _write(tmp_path, "core", "tools:\n  memory_update: {class: self}\n")
    classified = load_classifications(tmp_path)
    assert "create_task" in _unclassified(classified)


def test_the_guard_catches_a_name_that_is_not_a_tool(tmp_path):
    """A directory naming a tool TOOLS lacks leaves it in the stray set, which the guard rejects."""
    _write(tmp_path, "core", "tools:\n  no_such_tool: {class: read}\n")
    assert _stray(load_classifications(tmp_path)) == {"no_such_tool"}


def test_every_file_is_named_after_a_category_or_core():
    """A file stem is a TOOL_CATEGORIES key or core, and a tool's ability is that file's stem."""
    stems = {p.stem for p in ABILITIES_DIR.glob("*.yaml")}
    assert stems <= set(tools.TOOL_CATEGORIES) | {"core"}
    for name in TOOL_NAMES:
        homes = {c for c, members in tools.TOOL_CATEGORIES.items() if name in members} or {"core"}
        assert abilities.CLASSIFICATIONS[name].ability in homes, name


def test_load_reads_class_flags_and_ability_from_the_file(tmp_path):
    """A file's stem becomes the ability, and unlisted flags default to false."""
    _write(
        tmp_path, "mail", "tools:\n  a: {class: irreversible, outward: true}\n  b: {class: read}"
    )
    loaded = load_classifications(tmp_path)
    assert loaded["a"] == Classification("mail", "irreversible", True, False, False)
    assert loaded["b"] == Classification("mail", "read", False, False, False)


def test_a_tool_in_two_files_is_refused(tmp_path):
    """The same tool name in two files raises ValueError."""
    _write(tmp_path, "one", "tools:\n  a: {class: read}\n")
    _write(tmp_path, "two", "tools:\n  a: {class: self}\n")
    with pytest.raises(ValueError):
        load_classifications(tmp_path)


@pytest.mark.parametrize(
    "body",
    [
        "tools:\n  a: {class: read, colour: red}\n",
        "tools:\n  a: {class: read}\nextra: 1\n",
    ],
    ids=["per-tool key", "top-level key"],
)
def test_an_unknown_key_is_refused(tmp_path, body):
    """A key outside the format, at the top level or on a tool, raises ValueError."""
    _write(tmp_path, "one", body)
    with pytest.raises(ValueError):
        load_classifications(tmp_path)


@pytest.mark.parametrize(
    "body",
    [
        "tools:\n  a: {class: read}\n  a: {class: self}\n",
        "tools:\n  a: {class: read, taints: true, taints: false}\n",
    ],
    ids=["tool listed twice", "per-tool key repeated"],
)
def test_a_key_repeated_inside_one_file_is_refused(tmp_path, body):
    """A tool listed twice in a file, or a per-tool key repeated, raises ValueError."""
    _write(tmp_path, "one", body)
    with pytest.raises(ValueError):
        load_classifications(tmp_path)


@pytest.mark.parametrize("key", ["yes", "123"])
def test_a_tool_name_that_is_not_a_string_is_refused(tmp_path, key):
    """A bare yes: or 123: tool key, which YAML reads as a bool or an int, raises ValueError."""
    _write(tmp_path, "one", f"tools:\n  {key}: {{class: read}}\n")
    with pytest.raises(ValueError):
        load_classifications(tmp_path)


def test_a_bad_class_is_refused(tmp_path):
    """A class outside the five names raises ValueError."""
    _write(tmp_path, "one", "tools:\n  a: {class: dangerous}\n")
    with pytest.raises(ValueError):
        load_classifications(tmp_path)


def test_a_missing_class_is_refused(tmp_path):
    """A tool without a class raises ValueError."""
    _write(tmp_path, "one", "tools:\n  a: {outward: true}\n")
    with pytest.raises(ValueError):
        load_classifications(tmp_path)


@pytest.mark.parametrize("flag", ["outward", "egress", "taints"])
@pytest.mark.parametrize("value", ["yes please", "1", "'true'"])
def test_a_non_boolean_flag_is_refused(tmp_path, flag, value):
    """An outward, egress or taints value that is not a YAML boolean raises ValueError."""
    _write(tmp_path, "one", f"tools:\n  a: {{class: read, {flag}: {value}}}\n")
    with pytest.raises(ValueError):
        load_classifications(tmp_path)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("send_email", Classification("email", "irreversible", True, False, False, sensitive=True)),
        ("web_search", Classification("web", "read", False, True, True)),
        ("create_task", Classification("tasks", "self", False, False, False)),
        (
            "restart_container",
            Classification("homelab", "compensable", False, False, False, sensitive=True),
        ),
        ("get_tasks", Classification("tasks", "read", False, False, False)),
        ("search_knowledge_base", Classification("kb", "read", False, False, True)),
        ("get_email", Classification("email", "read", False, False, True)),
        ("memory_update", Classification("core", "compensable", False, False, False)),
        (
            "delegate_code_task",
            Classification("research", "compensable", False, False, False, sensitive=True),
        ),
        ("research", Classification("research", "compensable", False, True, True)),
        ("second_opinion", Classification("research", "compensable", False, True, True)),
        ("aggregate_search", Classification("web", "read", False, True, True)),
        ("search_places", Classification("places", "read", False, True, True)),
        ("read_sheet", Classification("sheets", "read", False, False, True)),
        (
            "delete_kb_source",
            Classification("kb", "irreversible", False, False, False, sensitive=True),
        ),
        ("run_automation", Classification("automations", "compensable", False, False, False)),
    ],
)
def test_the_class_table_rows_that_matter(name, expected):
    """A spot check of the class table: the stated class, ability and flags for 16 tools."""
    assert classification(name) == expected


def test_an_unknown_name_has_no_classification():
    """classification returns None for a name that is not in the table."""
    assert classification("no_such_tool") is None


async def test_a_plain_get_read_leaves_no_row(gateway, recorded_rows):
    """get_tasks is a read that does not taint, so it writes no row."""
    gateway.return_value = _http([])
    result = await tools.execute_tool("get_tasks", {"list_id": "l-1"}, CHAT)
    assert result.status == "success"
    assert recorded_rows == []


async def test_a_kb_search_leaves_a_row(gateway, recorded_rows):
    """search_knowledge_base taints, so it writes a row like any tainting read."""
    gateway.return_value = _http({"results": []})
    result = await tools.execute_tool("search_knowledge_base", {"query": "x"}, CHAT)
    assert result.status == "success"
    assert [r["tool"] for r in recorded_rows] == ["search_knowledge_base"]


async def test_a_tainting_read_leaves_a_row_even_when_cached(gateway, recorded_rows):
    """get_email writes a row on both calls, the second served from the cache."""
    gateway.return_value = _http({"id": "m-1", "body": "hello"})
    args = {"message_id": "m-1"}
    await tools.execute_tool("get_email", args, CHAT)
    await tools.execute_tool("get_email", args, CHAT)
    assert gateway.await_count == 1
    assert [(r["tool"], r["status"]) for r in recorded_rows] == [
        ("get_email", "done"),
        ("get_email", "done"),
    ]


async def test_a_self_write_leaves_a_row(gateway, recorded_rows):
    """create_task is class self, not read, so it writes a row."""
    await tools.execute_tool("create_task", {"list_id": "l-1", "title": "a"}, CHAT)
    assert [r["tool"] for r in recorded_rows] == ["create_task"]


async def test_an_unclassified_tool_leaves_a_row_with_no_class(monkeypatch, gateway, recorded_rows):
    """A write tool missing from CLASSIFICATIONS is still recorded, its class fields None."""
    kept = {k: v for k, v in abilities.CLASSIFICATIONS.items() if k != "create_task"}
    monkeypatch.setattr(abilities, "CLASSIFICATIONS", kept)
    await tools.execute_tool("create_task", {"list_id": "l-1", "title": "a"}, CHAT)
    [row] = recorded_rows
    assert row["tool"] == "create_task"
    assert (row["ability"], row["cls"], row["outward"]) == (None, None, None)


async def test_an_unclassified_read_leaves_a_row(monkeypatch, gateway, recorded_rows):
    """A read tool missing from CLASSIFICATIONS is recorded too, so an unknown class is visible."""
    kept = {k: v for k, v in abilities.CLASSIFICATIONS.items() if k != "get_tasks"}
    monkeypatch.setattr(abilities, "CLASSIFICATIONS", kept)
    gateway.return_value = _http([])
    await tools.execute_tool("get_tasks", {"list_id": "l-1"}, CHAT)
    assert [r["tool"] for r in recorded_rows] == ["get_tasks"]


async def test_a_row_carries_ability_class_and_outward(gateway, recorded_rows, memory_record):
    """send_email's row holds ability email, class irreversible and outward true."""
    args = {"to": "a@example.com", "subject": "hi", "body": "hi"}
    approval = memory_record.seed_held("send_email", args)
    ctx = ToolContext(
        actor="chat", session_id=str(SID), run_id=None, interactive=True, approval=approval
    )
    await tools.execute_tool("send_email", args, ctx)
    [row] = recorded_rows
    assert (row["ability"], row["cls"], row["outward"]) == ("email", "irreversible", True)


async def test_an_inward_write_row_carries_outward_false(gateway, recorded_rows):
    """create_task's row holds ability tasks, class self and outward false."""
    await tools.execute_tool("create_task", {"list_id": "l-1", "title": "a"}, CHAT)
    [row] = recorded_rows
    assert (row["ability"], row["cls"], row["outward"]) == ("tasks", "self", False)


@pytest.mark.real_record
async def test_open_row_writes_ability_class_and_outward(monkeypatch):
    """The real open_row puts the classification's ability, class and outward into the INSERT."""
    pool = RecordingPool()
    monkeypatch.setattr(db, "_pool", pool)
    ctx = ToolContext(actor="chat", session_id=str(SID), run_id=None, interactive=False)
    await store.open_row(
        ctx, "send_email", {"to": "a@example.com"}, classification("send_email"), Decision("allow")
    )
    sql, params = pool.calls[0]
    columns = sql.split("VALUES")[0]
    assert "ability" in columns and "class" in columns and "outward" in columns
    assert {"email", "irreversible"} <= set(params)
    assert [p for p in params if p is True] == [True]


@pytest.mark.real_record
async def test_open_row_writes_nulls_when_there_is_no_classification(monkeypatch):
    """With c None the real open_row sends None for ability, class and outward."""
    pool = RecordingPool()
    monkeypatch.setattr(db, "_pool", pool)
    ctx = ToolContext(
        actor="chat", session_id=str(SID), run_id="run-1", interactive=True, approval="42"
    )
    await store.open_row(ctx, "create_task", {"title": "a"}, None, Decision("allow"))
    params = pool.calls[0][1]
    assert sum(p is None for p in params) == 3
    assert not {"email", "tasks", "self"} & set(params)
