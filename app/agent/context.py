"""Who is making a tool call."""

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class ToolContext:
    actor: Literal["chat", "automation", "think"]
    session_id: str | None
    run_id: str | None
    interactive: bool
    approval: str | None = None
    tainted: bool = False
    releasing: bool = False
