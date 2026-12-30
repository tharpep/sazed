"""When a routine is next, and how a tap changes it."""

import calendar
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

GAPS_KEPT = 12
ONE_DAY = timedelta(days=1)


class Counted(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    from_: Literal["done"] = Field(alias="from")
    every: int = Field(ge=1, le=999)
    unit: Literal["days", "weeks", "months"]


class Weekday(BaseModel):
    """The same weekday every week; 0 is Sunday, as in the console."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    from_: Literal["weekday"] = Field(alias="from")
    weekday: int = Field(ge=0, le=6)


class Monthday(BaseModel):
    """The same day every month, or the month's last day when it is shorter."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    from_: Literal["monthday"] = Field(alias="from")
    day: int = Field(ge=1, le=31)


Rhythm = Annotated[Counted | Weekday | Monthday, Field(discriminator="from_")]


@dataclass(frozen=True)
class Routine:
    title: str
    rhythm: Counted | Weekday | Monthday
    last_done: date | None
    next: date
    gaps: list[int] = field(default_factory=list)
    prev: dict[str, Any] | None = None
    stopped: bool = False
    rev: int = 1


def _in_month(year: int, month: int, day: int) -> date:
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def _months_on(start: date, months: int, day: int) -> date:
    years, month = divmod(start.month - 1 + months, 12)
    return _in_month(start.year + years, month + 1, day)


def _occurrence(rhythm: Weekday | Monthday, start: date) -> date:
    """The rhythm's first day on or after `start`."""
    if isinstance(rhythm, Weekday):
        return start + timedelta(days=(rhythm.weekday - start.isoweekday()) % 7)
    this_month = _in_month(start.year, start.month, rhythm.day)
    return this_month if this_month >= start else _months_on(start, 1, rhythm.day)


def first_next(rhythm: Counted | Weekday | Monthday, last_done: date | None, today: date) -> date:
    """When a new or re-timed routine is next."""
    if not isinstance(rhythm, Counted):
        return _occurrence(rhythm, today)
    if last_done is None:
        return today
    if rhythm.unit == "months":
        return _months_on(last_done, rhythm.every, last_done.day)
    return last_done + timedelta(days=rhythm.every * (7 if rhythm.unit == "weeks" else 1))


def _after(routine: Routine, today: date) -> date:
    if isinstance(routine.rhythm, Counted):
        return first_next(routine.rhythm, today, today)
    return _occurrence(routine.rhythm, max(routine.next + ONE_DAY, today))


def caught_up(routine: Routine, today: date) -> Routine:
    """Let a missed fixed day go once the one after it is at most a day away."""
    if isinstance(routine.rhythm, Counted):
        return routine
    while routine.next < today:
        newer = _occurrence(routine.rhythm, routine.next + ONE_DAY)
        if newer - ONE_DAY > today:
            break
        routine = replace(routine, next=newer)
    return routine


def _before(routine: Routine, act: str) -> dict[str, Any]:
    return {
        "act": act,
        "last_done": routine.last_done.isoformat() if routine.last_done else None,
        "next": routine.next.isoformat(),
        "gaps": routine.gaps,
    }


def done(routine: Routine, today: date) -> Routine:
    """Tick it: a counted one starts again from today, a fixed one moves to its following day."""
    gaps = routine.gaps
    if routine.last_done and routine.last_done < today:
        gaps = [*gaps, (today - routine.last_done).days][-GAPS_KEPT:]
    return replace(
        routine,
        last_done=today,
        next=_after(routine, today),
        gaps=gaps,
        prev=_before(routine, "done"),
    )


def skip(routine: Routine, today: date) -> Routine:
    """Pass over this one without ticking it."""
    return replace(routine, next=_after(routine, today), prev=_before(routine, "skip"))


def later(routine: Routine, on: date) -> Routine:
    """Put it off to a chosen day."""
    return replace(routine, next=on, prev=_before(routine, "later"))


def stop(routine: Routine) -> Routine:
    """Take it off the list; the tap before it can still be undone once it is back."""
    return replace(routine, stopped=True)


def undo(routine: Routine) -> Routine:
    """Put back the state before the last tap."""
    if routine.stopped:
        return replace(routine, stopped=False)
    was = routine.prev
    if was is None:
        return routine
    return replace(
        routine,
        last_done=date.fromisoformat(was["last_done"]) if was["last_done"] else None,
        next=date.fromisoformat(was["next"]),
        gaps=was["gaps"],
        prev=None,
    )


def ticked_today(routine: Routine, today: date) -> bool:
    """Whether the last tap was today's tick, so its row offers Undo in place of Done."""
    return routine.prev is not None and routine.prev["act"] == "done" and routine.last_done == today


def edited(
    old: Routine | None,
    title: str,
    rhythm: Counted | Weekday | Monthday,
    last_done: date | None,
    today: date,
) -> Routine:
    """A new routine, or a changed one; a new name alone keeps when it is next."""
    if old is None:
        return Routine(title, rhythm, last_done, first_next(rhythm, last_done, today))
    if (rhythm, last_done) == (old.rhythm, old.last_done):
        return replace(old, title=title)
    return replace(
        old,
        title=title,
        rhythm=rhythm,
        last_done=last_done,
        next=first_next(rhythm, last_done, today),
        prev=None,
    )
