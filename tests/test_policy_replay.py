import json
from pathlib import Path

import pytest

from app.config import settings
from app.policy.replay import replay

CASES = json.loads((Path(__file__).parent / "fixtures" / "policy_replay.json").read_text())
ROW = {"tool": "add_issue_comment", "args": {}, "actor": "chat", "tainted": False}


@pytest.mark.parametrize("case", CASES, ids=lambda c: f"{c['actor']}-{c['tool']}-{c['expect']}")
def test_recorded_calls_get_their_expected_verdict(case):
    """A recorded call marked pause is refused by the current policy, and one marked allow runs."""
    decision = replay(case, case.get("overrides"))
    assert (decision.verdict, decision.reason) == (case["expect"], case["expect_reason"]), case[
        "why"
    ]


def test_an_override_flips_the_verdict():
    """Replaying with a tool's class changed to self lets a call the real class pauses run."""
    changed = {"add_issue_comment": {"class": "self", "outward": False}}
    assert replay(ROW).verdict == "pause"
    assert replay(ROW, changed).verdict == "allow"


@pytest.mark.parametrize("cls", ["read", "self", "reversible", "compensable"])
def test_an_override_keeps_a_sensitive_tool_pausing_with_strict_off(monkeypatch, cls):
    """Whatever class an override gives delete_file, it still pauses as needing confirmation."""
    monkeypatch.setattr(settings, "autonomy_line_strict", False)
    row = {"tool": "delete_file", "args": {"file_id": "f1"}, "actor": "chat", "tainted": False}

    decision = replay(row, {"delete_file": {"class": cls}})

    assert (decision.verdict, decision.reason) == ("pause", "delete_file needs confirmation")


@pytest.mark.parametrize(
    "overrides",
    [
        {"add_issue_comment": {"klass": "self"}},
        {"add_issue_comment": {"class": "safe"}},
        {"no_such_tool": {"class": "self"}},
    ],
    ids=["unknown-key", "unknown-class", "unknown-tool"],
)
def test_a_bad_override_is_refused(overrides):
    """An override with a stray key, a class outside the five, or an unknown tool raises."""
    with pytest.raises(ValueError):
        replay(ROW, overrides)
