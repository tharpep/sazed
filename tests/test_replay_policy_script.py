import json
from contextlib import asynccontextmanager

import pytest

from app.config import settings
from scripts import replay_policy
from scripts.replay_policy import changed_verdicts, fetch_rows, load_overrides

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


UNDO_ROW = {
    "tool": "vault_unfile_note",
    "args": {"path": "Homelab/a.md", "version": "f1"},
    "actor": "console",
    "interactive": True,
    "tainted": False,
}


class RecordedConnection:
    """The asyncpg connection fetch_rows opens: it keeps the queries and answers with one row."""

    def __init__(self, row):
        self.row, self.queries = row, []

    @asynccontextmanager
    async def transaction(self, readonly=False):
        yield

    async def fetch(self, sql, *params):
        self.queries.append(" ".join(sql.split()))
        return [self.row]

    async def close(self):
        pass


async def test_the_replay_reads_undo_of_so_an_unfile_row_is_not_blocked(monkeypatch):
    """fetch_rows selects undo_of, and a row that carries it replays past the undo-only block."""
    monkeypatch.setattr(settings, "autonomy_line_strict", True)
    stored = {**UNDO_ROW, "args": json.dumps(UNDO_ROW["args"]), "undo_of": 7}
    conn = RecordedConnection(stored)

    async def connect(dsn):
        return conn

    monkeypatch.setattr(replay_policy.asyncpg, "connect", connect)

    rows = await fetch_rows("postgresql://test", 10)

    [query] = conn.queries
    assert "undo_of" in query.split(" FROM ")[0]
    changed = changed_verdicts(rows, {"vault_unfile_note": {"class": "self", "outward": False}})
    assert [(c["tool"], c["before"], c["after"]) for c in changed] == [
        ("vault_unfile_note", "pause", "allow")
    ]
