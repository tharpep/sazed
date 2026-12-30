"""Every kind of phone message, with its settings before the owner changes any."""

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class KindState:
    """One kind as it stands now: what it is and how the owner has set it."""

    id: str
    name: str
    group: str
    on: bool
    repeats: str | None
    at_night: bool
    can_mute: bool
    muted_at: datetime | None = None


_TABLE = (
    ("question", "Sazed has a question", "needs", True, None, False, False, "Every time"),
    ("permission", "Something to approve", "needs", True, None, False, False, "Every time"),
    ("merge_call", "A pull request to merge", "needs", True, None, False, True, "Every time"),
    ("asked", "Something you asked for", "needs", True, None, False, False, "Every time"),
    ("service_down", "A service is down", "broke", True, None, True, False, "Every time"),
    ("app_down", "An app is down", "broke", True, None, False, False, "Every time"),
    ("storage_warning", "Storage is filling up", "broke", True, "worse", False, False,
     "Once, then only if it gets worse"),
    ("run_failed", "A job or automation failed", "broke", True, "worse", False, True,
     "Once, until it works again"),
    ("deploy_failed", "A deploy failed", "broke", True, "worse", False, True,
     "Once, until one works again"),
    ("spend_warning", "Spending is high", "broke", True, None, False, False,
     "Each time it passes a limit"),
    ("bill", "A bill is due", "date", True, None, False, False, "At 09:00 the day before"),
    ("task", "A task is due", "date", True, None, False, False, "At 09:00 on the day"),
    ("job_done", "A job finished", "never", False, None, False, False, "Every time"),
    ("routine", "Morning brief and scout", "never", False, None, False, False, "Every time"),
    ("session_quiet", "A session went quiet", "never", False, None, False, False, "Every time"),
    ("recovered", "A service is back", "never", False, None, False, False, "Every time"),
)  # fmt: skip

KINDS: dict[str, KindState] = {row[0]: KindState(*row[:7]) for row in _TABLE}
_WHEN = {row[0]: row[7] for row in _TABLE}


def when(kind: KindState) -> str:
    """The sentence the console shows for when this kind buzzes."""
    if not kind.on:
        return "Muted itself, waits in Held back" if kind.muted_at else "Waits in Held back"
    if kind.repeats == "daily":
        return "Once a day until it's fixed"
    return _WHEN[kind.id] + (", day or night" if kind.at_night else "")
