"""Whether a message buzzes now, waits for 07:00 or is held back: no I/O, the clock passed in."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.buzzes.kinds import KindState

LOCAL = ZoneInfo("America/New_York")
QUIET_FROM = 23
QUIET_UNTIL = 7
MUTE_AFTER = 3
LOOKED = timedelta(hours=1)

MUTED = "Muted itself. You left the last 3 alone"
OFF = "You turned this off"
NEWS = "News, nothing for you to do"
STILL_WORKING = "Often still working"
NO_WORSE = "No worse than when it last buzzed"
STILL_FAILING = "Still failing since "
LAST_DAY = "It buzzed in the last day"
QUIET = "Came in while quiet"
SEEN = "You saw it before it buzzed"
FIXED = "Fixed itself before it buzzed"
UNREACHED = "Your phone couldn't be reached. Trying again"
_REASONS = {
    "needs": "Something needs you",
    "broke": "Something broke",
    "date": "A date is close",
    "never": "You turned this on",
}


@dataclass(frozen=True)
class Notice:
    """One message asking to buzz."""

    subjects: list[str]
    level: int | None
    title: str
    message: str
    refs: dict[str, Any]
    url: str | None


@dataclass(frozen=True)
class Incident:
    """The newest open one of a kind about the same thing, buzzed or still waiting."""

    state: str
    at: datetime
    level: int | None
    buzzed_at: datetime | None


@dataclass(frozen=True)
class Verdict:
    """What happens to a message; `mute` turns its kind off, `warn` says the next one will."""

    state: str
    why: str
    mute: bool = False
    warn: bool = False


def is_quiet(now: datetime) -> bool:
    """True from 23:00 up to but not including 07:00, by the local `now`."""
    return now.hour >= QUIET_FROM or now.hour < QUIET_UNTIL


def quiet_ends(at: datetime) -> datetime:
    """The first 07:00 after the local time `at`."""
    end = at.replace(hour=QUIET_UNTIL, minute=0, second=0, microsecond=0)
    return end if at < end else end + timedelta(days=1)


def reason(kind: KindState) -> str:
    """Why a message of this kind buzzes."""
    return _REASONS[kind.group]


def held_as_repeat(why: str) -> bool:
    """True when `why` says a message was held for repeating an earlier one."""
    return why in (NO_WORSE, LAST_DAY) or why.startswith(STILL_FAILING)


def held_off(kind: KindState) -> str:
    """Why a message of a kind that is off is held."""
    if kind.muted_at:
        return MUTED
    if kind.id == "session_quiet":
        return STILL_WORKING
    return NEWS if kind.group == "never" else OFF


def _repeat(kind: KindState, notice: Notice, last: Incident, now: datetime) -> str | None:
    """Why this repeat of `last` is held, or None when it may go on."""
    if kind.repeats == "worse":
        if notice.level is not None and last.level is not None and notice.level > last.level:
            return None
        if kind.id == "storage_warning":
            return NO_WORSE
        return STILL_FAILING + last.at.astimezone(now.tzinfo).strftime("%A")
    if kind.repeats == "daily":
        waits = is_quiet(now) and not kind.at_night
        arrives = quiet_ends(now) if waits else now
        if last.state == "waiting" or arrives.date() <= last.buzzed_at.astimezone(LOCAL).date():
            return LAST_DAY
    return None


def times_left_alone(buzzed_at: list[datetime]) -> int:
    """How many times these buzzed; what came within an hour of the first of a burst is one."""
    times = 0
    first = None
    for at in sorted(buzzed_at):
        if first is None or at - first >= LOOKED:
            times += 1
            first = at
    return times


def will_mute(kind: KindState, left_alone: int) -> bool:
    """True when leaving one more buzz alone mutes this kind."""
    return kind.can_mute and left_alone == MUTE_AFTER - 1


def decide(
    kind: KindState, notice: Notice, last: Incident | None, left_alone: int, now: datetime
) -> Verdict:
    """The rule, first match wins: muting, off, a repeat, quiet hours, else buzz."""
    if kind.on and kind.can_mute and left_alone >= MUTE_AFTER:
        return Verdict("held", MUTED, mute=True)
    if not kind.on:
        return Verdict("held", held_off(kind))
    if last and (why := _repeat(kind, notice, last, now)):
        return Verdict("held", why)
    if is_quiet(now) and not kind.at_night:
        return Verdict("waiting", QUIET)
    return Verdict("buzzed", reason(kind), warn=will_mute(kind, left_alone))
