"""Replay a recorded tool call through the current policy, optionally with changed classes."""

from collections.abc import Callable
from typing import Any

from app import abilities
from app.agent import tools
from app.agent.context import ToolContext
from app.policy import Decision

Overrides = dict[str, dict[str, Any]]

_OVERRIDE_KEYS = frozenset({"class", "outward", "egress"})


def validate_overrides(overrides: Overrides) -> None:
    for name, entry in overrides.items():
        if name not in tools._tool_index:
            raise ValueError(f"override for {name!r}: no such tool")
        extra = set(entry) - _OVERRIDE_KEYS
        if extra:
            raise ValueError(f"override for {name!r} has unknown keys {sorted(extra)}")
        if entry.get("class") is not None and entry["class"] not in abilities.CLASSES:
            raise ValueError(f"override for {name!r} has class {entry['class']!r}")


def _classify(overrides: Overrides) -> Callable[[str], abilities.Classification | None]:
    validate_overrides(overrides)

    def classify(name: str) -> abilities.Classification | None:
        base = abilities.classification(name)
        if name not in overrides:
            return base
        entry = overrides[name]
        cls = entry.get("class", base.cls if base else None)
        if cls is None:
            return None
        return abilities.Classification(
            base.ability if base else "",
            cls,
            entry.get("outward", base.outward if base else False),
            entry.get("egress", base.egress if base else False),
            base.taints if base else False,
            base.sensitive if base else False,
        )

    return classify


def replay(row: dict[str, Any], overrides: Overrides | None = None) -> Decision:
    """The verdict the current policy gives a change_record-shaped row."""
    ctx = ToolContext(
        row["actor"],
        None,
        None,
        interactive=row.get("interactive", row["actor"] == "chat"),
        tainted=row["tainted"],
        undo_of=row.get("undo_of"),
    )
    classify = _classify(overrides) if overrides else abilities.classification
    return tools.check_call(row["tool"], row["args"], ctx, classify)
