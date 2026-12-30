"""When a phone message may buzz, waits for 07:00 or is held back: the rule and the kinds' text."""

from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

NY = ZoneInfo("America/New_York")
NOON = datetime(2026, 12, 29, 12, 0, tzinfo=NY)
NIGHT = datetime(2026, 12, 29, 3, 0, tzinfo=NY)
YESTERDAY = NOON - timedelta(days=1)
MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)

MUTED = "Muted itself. You left the last 3 alone"
OFF = "You turned this off"
NEWS = "News, nothing for you to do"
STILL_WORKING = "Often still working"
NO_WORSE = "No worse than when it last buzzed"
STILL_FAILING = "Still failing since Monday"
LAST_DAY = "It buzzed in the last day"
QUIET = "Came in while quiet"
NEEDS = "Something needs you"
BROKE = "Something broke"
DATE = "A date is close"
TURNED_ON = "You turned this on"

KINDS = [
    ("question", "Sazed has a question", "needs", True, None, False, False, "Every time"),
    ("permission", "Something to approve", "needs", True, None, False, False, "Every time"),
    ("merge_call", "A pull request to merge", "needs", True, None, False, True, "Every time"),
    ("asked", "Something you asked for", "needs", True, None, False, False, "Every time"),
    ("service_down", "A service is down", "broke", True, None, True, False,
     "Every time, day or night"),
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
]  # fmt: skip
IDS = [row[0] for row in KINDS]


def _rule():
    from app.buzzes import rule

    return rule


def _kinds():
    from app.buzzes import kinds

    return kinds


def _kind(kind_id: str, **changes):
    return replace(_kinds().KINDS[kind_id], **changes)


def _last(at=YESTERDAY, *, state="buzzed", level=None, buzzed_at=None):
    if buzzed_at is None and state == "buzzed":
        buzzed_at = at
    return _rule().Incident(state=state, at=at, level=level, buzzed_at=buzzed_at)


def _decide(kind_id, *, level=None, last=None, left_alone=0, now=NOON, **changes):
    """(state, why, mute, warn) for a notice of this kind, its default settings changed."""
    notice = _rule().Notice(
        subjects=["thing:1"], level=level, title="T", message="M", refs={}, url=None
    )
    verdict = _rule().decide(_kind(kind_id, **changes), notice, last, left_alone, now)
    assert isinstance(verdict, _rule().Verdict)
    return (verdict.state, verdict.why, verdict.mute, verdict.warn)


def _buzzed(why, *, warn=False):
    return ("buzzed", why, False, warn)


def _waiting():
    return ("waiting", QUIET, False, False)


def _held(why, *, mute=False):
    return ("held", why, mute, False)


def test_the_kinds_are_the_agreed_table():
    found = {
        key: (k.id, k.name, k.group, k.on, k.repeats, k.at_night, k.can_mute, k.muted_at)
        for key, k in _kinds().KINDS.items()
    }
    assert found == {row[0]: (*row[:7], None) for row in KINDS}


@pytest.mark.parametrize(("kind_id", "on", "when"), [(r[0], r[3], r[7]) for r in KINDS], ids=IDS)
def test_a_kind_at_its_defaults_says_when_it_buzzes(kind_id, on, when):
    assert _kinds().when(_kind(kind_id)) == (when if on else "Waits in Held back")


@pytest.mark.parametrize("kind_id", ["job_done", "routine", "session_quiet", "recovered"])
def test_a_news_kind_turned_on_says_every_time(kind_id):
    assert _kinds().when(_kind(kind_id, on=True)) == "Every time"


@pytest.mark.parametrize(
    ("kind_id", "changes", "when"),
    [
        ("question", {"on": False}, "Waits in Held back"),
        ("run_failed", {"on": False, "repeats": "daily"}, "Waits in Held back"),
        ("service_down", {"on": False}, "Waits in Held back"),
        ("run_failed", {"on": False, "muted_at": NOON}, "Muted itself, waits in Held back"),
        ("run_failed", {"repeats": "daily"}, "Once a day until it's fixed"),
        ("storage_warning", {"repeats": "daily"}, "Once a day until it's fixed"),
        ("run_failed", {"repeats": "daily", "at_night": True}, "Once a day until it's fixed"),
        ("app_down", {"at_night": True}, "Every time, day or night"),
        ("run_failed", {"at_night": True}, "Once, until it works again, day or night"),
        ("service_down", {"at_night": False}, "Every time"),
    ],
)
def test_the_text_follows_the_owners_settings(kind_id, changes, when):
    assert _kinds().when(_kind(kind_id, **changes)) == when


@pytest.mark.parametrize("left_alone", [3, 4, 30])
@pytest.mark.parametrize("kind_id", ["merge_call", "run_failed", "deploy_failed"])
def test_the_fourth_buzz_of_a_kind_left_alone_is_muted(kind_id, left_alone):
    assert _decide(kind_id, left_alone=left_alone) == _held(MUTED, mute=True)


@pytest.mark.parametrize(
    "kind_id", ["question", "permission", "asked", "service_down", "storage_warning", "bill"]
)
def test_a_kind_that_cannot_mute_buzzes_however_often_it_was_left_alone(kind_id):
    state, _, mute, warn = _decide(kind_id, left_alone=7)
    assert (state, mute, warn) == ("buzzed", False, False)


@pytest.mark.parametrize("now", [NOON, NIGHT], ids=["day", "night"])
def test_muting_comes_before_the_repeat_and_quiet_steps(now):
    got = _decide("run_failed", left_alone=3, last=_last(), now=now)
    assert got == _held(MUTED, mute=True)


def test_a_kind_already_off_is_not_muted_again():
    assert _decide("run_failed", on=False, left_alone=3) == _held(OFF)


@pytest.mark.parametrize("kind_id", ["question", "service_down", "run_failed", "bill"])
def test_a_kind_the_owner_turned_off_is_held(kind_id):
    assert _decide(kind_id, on=False) == _held(OFF)


@pytest.mark.parametrize("kind_id", ["merge_call", "run_failed"])
def test_a_muted_kind_stays_held_with_the_muted_reason(kind_id):
    assert _decide(kind_id, on=False, muted_at=YESTERDAY) == _held(MUTED)


def test_a_quiet_session_is_held_as_often_still_working():
    assert _decide("session_quiet") == _held(STILL_WORKING)


@pytest.mark.parametrize("kind_id", ["job_done", "routine", "recovered"])
def test_news_is_held_as_nothing_to_do(kind_id):
    assert _decide(kind_id) == _held(NEWS)


@pytest.mark.parametrize(
    ("kind_id", "changes", "why"),
    [
        ("run_failed", {"on": False}, OFF),
        ("service_down", {"on": False}, OFF),
        ("job_done", {}, NEWS),
        ("session_quiet", {}, STILL_WORKING),
    ],
)
def test_off_comes_before_the_repeat_and_quiet_steps(kind_id, changes, why):
    assert _decide(kind_id, last=_last(), now=NIGHT, **changes) == _held(why)


@pytest.mark.parametrize(
    ("before", "after"),
    [(85, 85), (85, 80), (None, 90), (85, None), (None, None)],
    ids=["same", "lower", "no earlier level", "no level now", "neither"],
)
def test_storage_no_worse_than_last_time_is_held(before, after):
    got = _decide("storage_warning", level=after, last=_last(level=before))
    assert got == _held(NO_WORSE)


def test_storage_at_a_higher_level_buzzes_again():
    got = _decide("storage_warning", level=90, last=_last(level=85))
    assert got == _buzzed(BROKE)


def test_storage_at_a_higher_level_at_night_waits():
    got = _decide("storage_warning", level=90, last=_last(level=85), now=NIGHT)
    assert got == _waiting()


@pytest.mark.parametrize("kind_id", ["run_failed", "deploy_failed"])
def test_a_failure_repeating_is_held_as_still_failing(kind_id):
    assert _decide(kind_id, last=_last()) == _held(STILL_FAILING)


@pytest.mark.parametrize(
    ("days_ago", "weekday"), [(0, "Tuesday"), (2, "Sunday"), (6, "Wednesday"), (8, "Monday")]
)
def test_still_failing_names_the_day_it_started(days_ago, weekday):
    got = _decide("run_failed", last=_last(NOON - timedelta(days=days_ago)))
    assert got == _held(f"Still failing since {weekday}")


def test_the_named_day_is_when_it_came_in_not_when_it_buzzed():
    sunday_night = datetime(2026, 12, 27, 23, 30, tzinfo=NY)
    last = _last(sunday_night, buzzed_at=datetime(2026, 12, 28, 7, 0, tzinfo=NY))
    assert _decide("run_failed", last=last) == _held("Still failing since Sunday")


def test_a_repeat_at_night_is_held_not_saved_for_the_morning():
    assert _decide("run_failed", last=_last(), now=NIGHT) == _held(STILL_FAILING)


def test_a_repeat_of_one_still_waiting_is_held():
    last = _last(YESTERDAY, state="waiting")
    assert _decide("run_failed", last=last, now=NIGHT) == _held(STILL_FAILING)


@pytest.mark.parametrize("kind_id", ["question", "app_down", "spend_warning"])
def test_a_kind_without_a_repeat_rule_buzzes_despite_an_earlier_one(kind_id):
    assert _decide(kind_id, last=_last(NOON - MINUTE))[0] == "buzzed"


@pytest.mark.parametrize("ago", [MINUTE, 12 * HOUR])
def test_daily_is_held_on_the_day_it_buzzed(ago):
    got = _decide("run_failed", repeats="daily", last=_last(NOON - ago))
    assert got == _held(LAST_DAY)


@pytest.mark.parametrize("ago", [12 * HOUR + MINUTE, 72 * HOUR])
def test_daily_buzzes_again_on_a_later_day(ago):
    got = _decide("run_failed", repeats="daily", last=_last(NOON - ago))
    assert got == _buzzed(BROKE)


@pytest.mark.parametrize(("hour", "minute"), [(0, 0), (3, 1), (6, 59), (23, 30)])
def test_a_nightly_failure_waits_every_night_for_the_next_morning(hour, minute):
    now = NOON.replace(hour=hour, minute=minute)
    before = NOON.replace(hour=7) - timedelta(days=0 if hour == 23 else 1)
    assert _decide("run_failed", repeats="daily", last=_last(before), now=now) == _waiting()


def test_daily_at_night_buzzes_once_on_each_date():
    night = {"repeats": "daily", "at_night": True}
    last = _last(NOON.replace(hour=3))
    late = NOON.replace(hour=23, minute=30)
    assert _decide("run_failed", **night, last=last, now=late) == _held(LAST_DAY)


@pytest.mark.parametrize(
    ("minutes", "times"),
    [([], 0), ([0], 1), ([0, 20, 59], 1), ([0, 60], 2), ([0, 40, 80, 120], 2), ([90, 0], 2)],
)
def test_a_burst_counts_as_one_time(minutes, times):
    assert _rule().times_left_alone([NOON + m * MINUTE for m in minutes]) == times


def test_daily_counts_from_the_buzz_not_from_when_it_came_in():
    last = _last(NOON - 30 * HOUR, buzzed_at=NOON - 2 * HOUR)
    assert _decide("run_failed", repeats="daily", last=last) == _held(LAST_DAY)


def test_daily_holds_while_the_last_one_still_waits_however_old():
    last = _last(NOON - 48 * HOUR, state="waiting")
    assert _decide("run_failed", repeats="daily", last=last) == _held(LAST_DAY)


def test_daily_holds_a_higher_level_too():
    last = _last(NOON - HOUR, level=85)
    got = _decide("storage_warning", repeats="daily", level=95, last=last)
    assert got == _held(LAST_DAY)


def test_daily_after_a_day_still_waits_at_night():
    got = _decide("run_failed", repeats="daily", last=_last(NIGHT - 25 * HOUR), now=NIGHT)
    assert got == _waiting()


@pytest.mark.parametrize(
    ("clock", "state"),
    [
        ((22, 59, 59), "buzzed"),
        ((23, 0, 0), "waiting"),
        ((23, 59, 59), "waiting"),
        ((0, 0, 0), "waiting"),
        ((6, 59, 59), "waiting"),
        ((7, 0, 0), "buzzed"),
    ],
    ids=lambda v: v if isinstance(v, str) else ":".join(f"{part:02d}" for part in v),
)
def test_both_edges_of_quiet_hours(clock, state):
    hour, minute, second = clock
    now = NOON.replace(hour=hour, minute=minute, second=second)
    assert _decide("app_down", now=now)[0] == state


def test_a_service_outage_buzzes_at_night():
    assert _decide("service_down", now=NIGHT) == _buzzed(BROKE)


def test_an_app_outage_at_night_waits():
    assert _decide("app_down", now=NIGHT) == _waiting()


def test_a_service_outage_turned_off_is_held_at_night():
    assert _decide("service_down", on=False, now=NIGHT) == _held(OFF)


def test_a_kind_allowed_at_night_buzzes_at_night():
    assert _decide("question", at_night=True, now=NIGHT) == _buzzed(NEEDS)


def test_a_service_outage_not_allowed_at_night_waits():
    assert _decide("service_down", at_night=False, now=NIGHT) == _waiting()


@pytest.mark.parametrize(
    ("kind_id", "why"),
    [
        ("question", NEEDS),
        ("permission", NEEDS),
        ("merge_call", NEEDS),
        ("asked", NEEDS),
        ("service_down", BROKE),
        ("app_down", BROKE),
        ("storage_warning", BROKE),
        ("run_failed", BROKE),
        ("deploy_failed", BROKE),
        ("spend_warning", BROKE),
        ("bill", DATE),
        ("task", DATE),
    ],
)
def test_the_reason_for_a_buzz_follows_the_group(kind_id, why):
    assert _decide(kind_id) == _buzzed(why)


@pytest.mark.parametrize("kind_id", ["job_done", "routine", "session_quiet", "recovered"])
def test_a_news_kind_the_owner_turned_on_buzzes(kind_id):
    assert _decide(kind_id, on=True) == _buzzed(TURNED_ON)


def test_a_news_kind_the_owner_turned_on_still_waits_at_night():
    assert _decide("job_done", on=True, now=NIGHT) == _waiting()


@pytest.mark.parametrize("left_alone", [0, 1])
def test_the_first_two_buzzes_carry_no_warning(left_alone):
    assert _decide("run_failed", left_alone=left_alone) == _buzzed(BROKE)


@pytest.mark.parametrize("kind_id", ["merge_call", "run_failed", "deploy_failed"])
def test_the_third_buzz_of_a_kind_left_alone_warns(kind_id):
    state, _, mute, warn = _decide(kind_id, left_alone=2)
    assert (state, mute, warn) == ("buzzed", False, True)


@pytest.mark.parametrize("kind_id", ["question", "service_down", "storage_warning"])
def test_a_kind_that_cannot_mute_never_warns(kind_id):
    assert _decide(kind_id, left_alone=2)[3] is False


def test_nothing_that_waits_or_is_held_warns():
    assert _decide("run_failed", left_alone=2, now=NIGHT) == _waiting()
    assert _decide("run_failed", left_alone=2, last=_last()) == _held(STILL_FAILING)
