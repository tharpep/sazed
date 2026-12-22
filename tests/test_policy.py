"""Policy core (plans/12 phase 1): today's rules moved into app.policy with behavior unchanged."""

import pytest
from pydantic import ValidationError

from app.automations.models import GatewayAction
from app.config import settings
from app.jobs import service
from app.policy import Decision, GatewayWrite, StartJob, ToolCall, counts_toward_cap, decide


def tool_call(**over) -> ToolCall:
    """A ToolCall for an inward, reversible, unsensitive chat call; keywords override a field."""
    fields = {
        "tool": "create_event",
        "args_hash": "h",
        "actor": "chat",
        "interactive": True,
        "cls": "reversible",
        "outward": False,
        "egress": False,
        "tainted": False,
        "in_sensitive_tools": False,
    }
    return ToolCall(**(fields | over))


@pytest.mark.parametrize("interactive", [True, False])
def test_a_sensitive_tool_pauses_whether_or_not_someone_can_answer(monkeypatch, interactive):
    """A sensitive tool pauses for an interactive and a non-interactive caller alike."""
    monkeypatch.setattr(settings, "confirmation_required", True)
    call = tool_call(tool="send_email", interactive=interactive, in_sensitive_tools=True)
    assert decide(call).verdict == "pause"
    assert decide(tool_call(tool="get_events", interactive=interactive, cls="read")).verdict == (
        "allow"
    )


def test_the_confirmation_switch_does_not_change_the_verdict(monkeypatch):
    """With confirmation_required off, a sensitive tool still pauses (the switch is chat's park)."""
    monkeypatch.setattr(settings, "confirmation_required", False)
    call = tool_call(tool="send_email", in_sensitive_tools=True)
    assert decide(call).verdict == "pause"


@pytest.mark.parametrize("actor", ["chat", "think"])
def test_rule_4_pauses_egress_in_a_tainted_run(actor):
    """A tainted call that sends data out pauses for chat and think, even a read."""
    call = tool_call(tool="fetch_url", actor=actor, cls="read", egress=True, tainted=True)
    assert decide(call) == Decision(
        "pause", "fetch_url sends data out and this run read outside content"
    )


@pytest.mark.parametrize("actor", ["chat", "automation", "think"])
def test_rule_4_leaves_egress_alone_when_the_run_is_not_tainted(actor):
    """The same egress call allows in an untainted run."""
    call = tool_call(tool="fetch_url", actor=actor, cls="read", egress=True, tainted=False)
    assert decide(call).verdict == "allow"


@pytest.mark.parametrize("actor", ["chat", "automation", "think"])
@pytest.mark.parametrize(
    ("tool", "cls"),
    [
        ("memory_update", "compensable"),
        ("create_automation", "reversible"),
        ("update_automation", "compensable"),
        ("send_to_device", "self"),
    ],
)
def test_rule_4_pauses_memory_and_automation_writes_for_every_actor(monkeypatch, actor, tool, cls):
    """memory_update, the automation writes and send_to_device pause when tainted, chat included."""
    monkeypatch.setattr(settings, "autonomy_line_strict", False)
    call = tool_call(tool=tool, actor=actor, cls=cls, tainted=True)
    assert decide(call) == Decision("pause", f"{tool} in a run that read outside content")
    assert decide(tool_call(tool=tool, actor=actor, cls=cls)).verdict == "allow"


@pytest.mark.parametrize("actor", ["automation", "think"])
@pytest.mark.parametrize("cls", ["reversible", "compensable"])
def test_rule_4_pauses_a_write_for_think_and_automation(actor, cls):
    """A tainted think or automation write pauses with the write reason."""
    call = tool_call(tool="create_event", actor=actor, cls=cls, tainted=True)
    assert decide(call) == Decision(
        "pause", "create_event is a write in a run that read outside content"
    )
    assert decide(tool_call(tool="create_event", actor=actor, cls=cls)).verdict == "allow"


@pytest.mark.parametrize("cls", ["reversible", "compensable"])
def test_rule_4_lets_a_tainted_chat_write_follow_rules_1_to_3(monkeypatch, cls):
    """A tainted chat's other non-egress write runs unless rule 3 pauses it."""
    monkeypatch.setattr(settings, "autonomy_line_strict", False)
    assert decide(tool_call(tool="create_event", cls=cls, tainted=True)).verdict == "allow"
    monkeypatch.setattr(settings, "autonomy_line_strict", True)
    assert decide(tool_call(tool="create_event", cls=cls, tainted=True)) == Decision(
        "pause", f"create_event is {cls} and autonomy_line_strict is on"
    )


@pytest.mark.parametrize("actor", ["chat", "automation", "think"])
@pytest.mark.parametrize("cls", ["read", "self"])
def test_rule_4_lets_read_and_self_run_in_a_tainted_run(actor, cls):
    """A tainted run's read and self calls still run, including a read that taints."""
    assert decide(tool_call(tool="get_tasks", actor=actor, cls=cls, tainted=True)).verdict == (
        "allow"
    )


@pytest.mark.parametrize("actor", ["chat", "automation", "think"])
def test_rule_4_comes_after_rules_1_to_3(actor):
    """A tainted irreversible egress call pauses with rule 2's reason, not rule 4's."""
    call = tool_call(tool="send_thing", actor=actor, cls="irreversible", egress=True, tainted=True)
    assert decide(call) == Decision("pause", "send_thing is irreversible")


def test_model_allowlist_per_agent():
    assert decide(StartJob("claude", "console", model="claude-sonnet-5-5")).verdict == "allow"
    assert decide(StartJob("claude", "console", model="claude-sonnet-5-6")).verdict == "allow"
    assert decide(StartJob("claude", "console", model="claude-opus-5-6")).verdict == "allow"
    blocked = decide(StartJob("claude", "console", model="claude-fable-5-1"))
    assert blocked.verdict == "block"
    assert blocked.reason.startswith("model 'claude-fable-5-1' is not allowed for claude.")
    assert decide(StartJob("agy", "console", model="claude-sonnet-5-5")).verdict == "block"


def test_excluded_repos_match_case_insensitively(monkeypatch):
    monkeypatch.setattr(settings, "code_task_excluded_repos", ["tharpep/Trusted-Model-Registry"])
    blocked = decide(StartJob("claude", "console", repo="tharpep/trusted-model-registry"))
    assert decide(StartJob("claude", "mcp", repo="tharpep/TRUSTED-model-registry")).verdict == (
        "block"
    )
    assert blocked.verdict == "block"
    assert blocked.reason.endswith("is excluded from code tasks")
    assert decide(StartJob("claude", "console", repo="tharpep/sazed")).verdict == "allow"


def test_daily_cap_applies_only_to_jobs_sazed_starts_itself(monkeypatch):
    monkeypatch.setattr(settings, "jobs_daily_cap_claude", 5)
    for requested_by in ("automation-run:1", "think:x", "ci-fix:1", "sazed"):
        assert counts_toward_cap(requested_by)
        assert decide(StartJob("claude", requested_by, used_today=5)).verdict == "block"
        assert decide(StartJob("claude", requested_by, used_today=4)).verdict == "allow"
    for requested_by in ("console", "mcp", "session:abc"):
        assert not counts_toward_cap(requested_by)
        assert decide(StartJob("claude", requested_by, used_today=99)).verdict == "allow"


def test_cap_message_is_unchanged(monkeypatch):
    monkeypatch.setattr(settings, "jobs_daily_cap_agy", 20)
    reason = decide(StartJob("agy", "automation-run:1", used_today=20)).reason
    assert reason == (
        "daily cap reached for agy (20/20 jobs in the last 24 hours). "
        "It frees up as older jobs age out."
    )


def test_gateway_writes_limited_to_the_allowlist():
    assert decide(GatewayWrite("GET", "/homelab/services")).verdict == "allow"
    assert decide(GatewayWrite("POST", "/notify")).verdict == "allow"
    blocked = decide(GatewayWrite("POST", "/email/send"))
    assert blocked.verdict == "block"
    assert "direct gateway writes are limited to: POST /notify." in blocked.reason


def test_gateway_action_model_still_rejects_writes():
    with pytest.raises(ValidationError, match="direct gateway writes are limited to"):
        GatewayAction(method="POST", path="/email/send")
    assert GatewayAction(method="POST", path="/notify", body={"message": "hi"}).path == "/notify"


def test_job_service_raises_the_policy_reason():
    with pytest.raises(service.JobError, match="is not allowed for agy"):
        service._check_model("agy", "claude-fable-5-1")


async def test_check_cap_counts_only_capped_requesters(monkeypatch):
    calls = []

    async def count_recent(agent):
        calls.append(agent)
        return 99

    monkeypatch.setattr(service.store, "count_recent", count_recent)
    await service._check_cap("claude", "console")  # uncapped: no count, no error
    assert calls == []
    with pytest.raises(service.JobError, match="daily cap reached for claude"):
        await service._check_cap("claude", "automation-run:1")
    assert calls == ["claude"]
