import pytest

from scripts.replay_policy import changed_verdicts, load_overrides

ROWS = [
    {"tool": "add_issue_comment", "args": {}, "actor": "chat", "tainted": False},
    {"tool": "get_email", "args": {}, "actor": "chat", "tainted": False},
]


def test_only_rows_whose_verdict_changes_are_reported(tmp_path):
    path = tmp_path / "overrides.yaml"
    path.write_text("add_issue_comment: {class: self, outward: false}\n")
    assert changed_verdicts(ROWS, load_overrides(path)) == [
        {
            "tool": "add_issue_comment",
            "actor": "chat",
            "tainted": False,
            "before": "pause",
            "after": "allow",
        }
    ]


def test_no_overrides_report_nothing():
    assert changed_verdicts(ROWS, {}) == []


def test_a_bad_overrides_file_is_refused(tmp_path):
    path = tmp_path / "overrides.yaml"
    path.write_text("no_such_tool: {class: self}\n")
    with pytest.raises(ValueError):
        load_overrides(path)
