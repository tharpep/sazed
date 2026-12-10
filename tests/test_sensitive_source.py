"""Card 08add740: the tools that pause as sensitive are declared in the ability files, once."""

import re
from pathlib import Path

import pytest
import yaml

import app
from app import abilities
from app.abilities import Classification, load_classifications
from app.agent import tools
from app.agent.context import ToolContext
from app.config import Settings
from tests.conftest import sensitive, sensitive_names

ABILITIES_DIR = Path(abilities.__file__).parent
APP_DIR = Path(app.__file__).parent
CHAT = ToolContext(actor="chat", session_id=None, run_id=None, interactive=True)
SENSITIVE_BEFORE = {
    "delegate_code_task",
    "resume_job",
    "draft_email",
    "send_email",
    "reply_to_email",
    "delete_event",
    "delete_task",
    "delete_file",
    "delete_kb_source",
    "delete_journal_entry",
    "delete_recurring_charge",
    "delete_income",
    "restart_container",
    "start_container",
    "delete_automation",
}
SETTING_NAME = re.compile(r"(?<!in_)sensitive_tools")


def _declared_in_yaml() -> set[str]:
    declared: set[str] = set()
    for path in ABILITIES_DIR.glob("*.yaml"):
        entries = yaml.safe_load(path.read_text(encoding="utf-8"))["tools"]
        declared |= {name for name, entry in entries.items() if entry.get("sensitive") is True}
    return declared


def test_the_ability_files_declare_the_tools_that_were_sensitive():
    """The YAML holds exactly the fifteen tools the settings list held, and the loader agrees."""
    assert _declared_in_yaml() == SENSITIVE_BEFORE
    assert sensitive_names() == SENSITIVE_BEFORE


def test_a_tool_is_sensitive_only_when_its_entry_says_true(tmp_path):
    """`sensitive: true` loads as True; an entry without the key loads as False."""
    (tmp_path / "mail.yaml").write_text(
        "tools:\n  a: {class: read, sensitive: true}\n  b: {class: read}\n", encoding="utf-8"
    )
    loaded = load_classifications(tmp_path)
    assert (loaded["a"].sensitive, loaded["b"].sensitive) == (True, False)


def test_a_sensitive_flag_that_is_not_true_or_false_is_refused(tmp_path):
    """The flag is read like outward and egress: `sensitive: maybe` is refused, `true` is not."""
    (tmp_path / "mail.yaml").write_text("tools:\n  a: {class: read, sensitive: true}\n")
    assert load_classifications(tmp_path)["a"].sensitive is True

    (tmp_path / "mail.yaml").write_text("tools:\n  a: {class: read, sensitive: maybe}\n")
    with pytest.raises(ValueError):
        load_classifications(tmp_path)


def test_check_call_pauses_a_tool_the_classification_marks_sensitive():
    """A read that would allow pauses with the confirmation reason once its entry is sensitive."""
    plain = Classification("tasks", "read", False, False, False, sensitive=False)
    marked = Classification("tasks", "read", False, False, False, sensitive=True)

    assert tools.check_call("get_tasks", {}, CHAT, lambda _: plain).verdict == "allow"
    paused = tools.check_call("get_tasks", {}, CHAT, lambda _: marked)
    assert (paused.verdict, paused.reason) == ("pause", "get_tasks needs confirmation")


def test_check_call_reads_sensitivity_from_the_loaded_classifications(monkeypatch):
    """With no classify argument, check_call follows the classifications the helper edits."""
    sensitive(monkeypatch, "get_tasks")
    assert sensitive_names() == {"get_tasks"}
    assert tools.check_call("get_tasks", {}, CHAT).verdict == "pause"

    sensitive(monkeypatch)
    assert tools.check_call("get_tasks", {}, CHAT).verdict == "allow"


def test_no_sensitive_tools_setting_is_left():
    """Settings has no sensitive_tools field, and config.py never names it."""
    assert "sensitive_tools" not in Settings.model_fields
    assert "sensitive_tools" not in (APP_DIR / "config.py").read_text(encoding="utf-8")


def test_no_code_in_app_reads_a_sensitive_tools_setting():
    """Only the policy's in_sensitive_tools field keeps the name; nothing else in app/ does."""
    stray = {
        path.relative_to(APP_DIR).as_posix()
        for path in APP_DIR.rglob("*.py")
        if SETTING_NAME.search(path.read_text(encoding="utf-8"))
    }
    assert stray == set()
