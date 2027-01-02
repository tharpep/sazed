"""Who is making a tool call."""

from dataclasses import dataclass, field
from typing import Literal

from app.policy import PolicySnapshot


@dataclass(frozen=True)
class ToolContext:
    actor: Literal["chat", "automation", "think", "console"]
    session_id: str | None
    run_id: str | None
    interactive: bool
    approval: str | None = None
    tainted: bool = False
    releasing: bool = False
    undo_of: int | None = None
    policy: PolicySnapshot | None = field(default=None, compare=False)


FILING_TOOL = "vault_file_note"
PUT_TOOL = "vault_put_on_list"
START_TOOL = "vault_start_list"
FILER_ONLY_TOOLS = frozenset({FILING_TOOL, PUT_TOOL, START_TOOL})
UNDO_TOOL = "vault_unfile_note"
TAKE_OFF_TOOL = "vault_take_off_list"
STOP_TOOL = "vault_take_back_list"
UNDO_ONLY_TOOLS = frozenset({UNDO_TOOL, TAKE_OFF_TOOL, STOP_TOOL})
FILER = ToolContext(actor="automation", session_id=None, run_id="notes-filer", interactive=False)


def is_filer(ctx: ToolContext) -> bool:
    """True for the notes filer's own call, or the release of one it held."""
    return (ctx.actor, ctx.session_id, ctx.run_id, ctx.interactive) == (
        FILER.actor,
        FILER.session_id,
        FILER.run_id,
        FILER.interactive,
    )
