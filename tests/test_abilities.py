"""Card c0209fa4, slice 2: every tool is classified once; a plain read leaves no row."""

import ast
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
ROOT = Path(abilities.__file__).parent.parent.parent
DRILL = "tests/test_undo_drill.py::test_filing_round_trip"


def _write(directory: Path, stem: str, body: str) -> None:
    (directory / f"{stem}.yaml").write_text(body, encoding="utf-8")


def _unclassified(classified: dict[str, Classification]) -> set[str]:
    return set(TOOL_NAMES) - set(classified)


def _stray(classified: dict[str, Classification]) -> set[str]:
    return set(classified) - set(TOOL_NAMES)


@pytest.fixture
def recipes():
    from app.abilities import undo

    return undo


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


def _entries(directory: Path) -> dict[str, dict]:
    """Every tool's raw manifest entry, keyed by tool name."""
    entries: dict[str, dict] = {}
    for path in sorted(directory.glob("*.yaml")):
        entries |= yaml.safe_load(path.read_text(encoding="utf-8"))["tools"]
    return entries


def _undo_names_no_tool(entries: dict[str, dict], tool_names: set[str]) -> set[str]:
    return {n for n, e in entries.items() if e.get("undo") and e["undo"] not in tool_names}


def _undo_without_recipe(entries: dict[str, dict], recipe_tools: set[str]) -> set[str]:
    return {n for n, e in entries.items() if e.get("undo") and n not in recipe_tools}


def _recipe_without_entry(entries: dict[str, dict], recipe_tools: set[str]) -> set[str]:
    return {n for n in recipe_tools if not entries.get(n, {}).get("undo")}


def _missing_drills(entries: dict[str, dict], root: Path) -> set[str]:
    """Drills whose file does not parse or does not define the named test function."""
    missing: set[str] = set()
    for entry in entries.values():
        drill = entry.get("drill")
        if not drill:
            continue
        file, _, function = drill.partition("::")
        try:
            tree = ast.parse((root / file).read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            missing.add(drill)
            continue
        defined = {
            n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
        }
        if function not in defined:
            missing.add(drill)
    return missing


def test_filing_names_its_undo_and_its_drill_and_the_undo_tool_is_reversible():
    """vault_file_note is undone by vault_unfile_note and drilled; the undo has neither."""
    filing = classification("vault_file_note")
    assert (filing.cls, filing.undo, filing.drilled) == ("reversible", "vault_unfile_note", True)
    assert _entries(ABILITIES_DIR)["vault_file_note"]["drill"] == DRILL
    unfile = classification("vault_unfile_note")
    assert (unfile.cls, unfile.undo, unfile.drilled) == ("reversible", None, False)
    assert (unfile.outward, unfile.egress, unfile.taints, unfile.sensitive) == (False,) * 4


def test_a_tool_with_no_undo_is_not_drilled():
    """memory_update names no undo and no drill, so both fields are at their defaults."""
    assert (classification("memory_update").undo, classification("memory_update").drilled) == (
        None,
        False,
    )


def test_load_reads_undo_and_drill_from_the_file(tmp_path):
    """An undo is kept as the tool's name, and a drill makes the tool drilled."""
    _write(
        tmp_path,
        "core",
        "tools:\n  a: {class: reversible, undo: b, drill: tests/test_x.py::test_a}\n"
        "  b: {class: reversible}\n  c: {class: reversible, undo: b}\n",
    )
    loaded = load_classifications(tmp_path)
    assert (loaded["a"].undo, loaded["a"].drilled) == ("b", True)
    assert (loaded["b"].undo, loaded["b"].drilled) == (None, False)
    assert (loaded["c"].undo, loaded["c"].drilled) == ("b", False)


def test_every_undo_names_a_tool_and_has_a_recipe_and_every_recipe_has_an_entry(recipes):
    """The four manifest rules hold for the real manifests, recipes and tool list."""
    entries = _entries(ABILITIES_DIR)
    recipe_tools = set(recipes.RECIPES)
    assert _undo_names_no_tool(entries, set(TOOL_NAMES)) == set()
    assert _undo_without_recipe(entries, recipe_tools) == set()
    assert _missing_drills(entries, ROOT) == set()
    assert _recipe_without_entry(entries, recipe_tools) == set()
    assert recipe_tools == {"vault_file_note", "vault_put_on_list", "vault_start_list"}


def test_the_guard_catches_an_undo_that_names_no_tool(tmp_path):
    """An undo naming a tool TOOLS lacks is flagged."""
    _write(tmp_path, "core", "tools:\n  vault_file_note: {class: reversible, undo: no_such}\n")
    assert _undo_names_no_tool(_entries(tmp_path), set(TOOL_NAMES)) == {"vault_file_note"}


def test_the_guard_catches_an_undo_with_no_recipe(tmp_path, recipes):
    """An undo on a tool that has no recipe is flagged, and one with a recipe is not."""
    _write(
        tmp_path,
        "core",
        "tools:\n  create_task: {class: self, undo: vault_unfile_note}\n"
        "  vault_file_note: {class: reversible, undo: vault_unfile_note}\n",
    )
    assert _undo_without_recipe(_entries(tmp_path), set(recipes.RECIPES)) == {"create_task"}


def test_the_guard_catches_a_recipe_with_no_manifest_entry(tmp_path):
    """A recipe whose tool names no undo in the manifests is flagged."""
    _write(tmp_path, "core", "tools:\n  vault_file_note: {class: reversible}\n")
    assert _recipe_without_entry(_entries(tmp_path), {"vault_file_note"}) == {"vault_file_note"}


@pytest.mark.parametrize(
    "drill",
    [
        "tests/test_here.py::test_missing",
        "tests/test_gone.py::test_here",
        "tests/test_here.py::test_not_a_function",
    ],
    ids=["function-missing", "file-missing", "name-is-not-a-function"],
)
def test_the_guard_catches_a_drill_naming_a_missing_test(tmp_path, drill):
    """A drill naming a file that is absent, or a function the file does not define, is flagged."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_here.py").write_text(
        "not_a_function = 1\n\n\ndef test_here():\n    pass\n", encoding="utf-8"
    )
    manifests = tmp_path / "abilities"
    manifests.mkdir()
    _write(manifests, "core", f"tools:\n  a: {{class: reversible, drill: '{drill}'}}\n")
    assert _missing_drills(_entries(manifests), tmp_path) == {drill}


@pytest.mark.parametrize("keyword", ["async def", "def"])
def test_the_guard_accepts_a_drill_that_names_a_defined_test(tmp_path, keyword):
    """A drill naming a sync or async test function the file defines is not flagged."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_here.py").write_text(
        f"{keyword} test_here():\n    pass\n", encoding="utf-8"
    )
    manifests = tmp_path / "abilities"
    manifests.mkdir()
    drill = "tests/test_here.py::test_here"
    _write(manifests, "core", f"tools:\n  a: {{class: reversible, drill: {drill}}}\n")
    assert _missing_drills(_entries(manifests), tmp_path) == set()
