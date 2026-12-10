"""Who is making a tool call."""

from dataclasses import dataclass, field
from typing import Literal

from app.policy import PolicySnapshot


@dataclass(frozen=True)
class ToolContext:
    actor: Literal["chat", "automation", "think"]
    session_id: str | None
    run_id: str | None
    interactive: bool
    approval: str | None = None
    tainted: bool = False
    releasing: bool = False
    policy: PolicySnapshot | None = field(default=None, compare=False)
