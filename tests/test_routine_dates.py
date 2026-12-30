"""When a routine is next: counted from the last time, or on fixed days."""

from datetime import date

import pytest
from pydantic import TypeAdapter, ValidationError

from app.routines import dates
from app.routines.dates import Rhythm, Routine

TUESDAY = date(2026, 12, 29)
RHYTHM = TypeAdapter(Rhythm)


def _rhythm(**fields):
    return RHYTHM.validate_python(fields)


TWO_WEEKS = _rhythm(**{"from": "done", "every": 2, "unit": "weeks"})
WEDNESDAYS = _rhythm(**{"from": "weekday", "weekday": 3})
LAST_DAY = _rhythm(**{"from": "monthday", "day": 31})


def _routine(rhythm, next_day, last_done=None, gaps=()):
    return Routine("Bins", rhythm, last_done, date.fromisoformat(next_day), list(gaps))


@pytest.mark.parametrize(
    ("rhythm", "last_done", "expected"),
    [
        (TWO_WEEKS, None, "2026-12-29"),
        (TWO_WEEKS, "2026-12-20", "2027-01-03"),
        (_rhythm(**{"from": "done", "every": 10, "unit": "days"}), "2026-12-25", "2027-01-04"),
        (_rhythm(**{"from": "done", "every": 3, "unit": "months"}), "2026-11-30", "2027-02-28"),
        (_rhythm(**{"from": "done", "every": 14, "unit": "months"}), "2026-12-31", "2028-02-29"),
        (_rhythm(**{"from": "weekday", "weekday": 2}), None, "2026-12-29"),
        (_rhythm(**{"from": "weekday", "weekday": 0}), None, "2027-01-03"),
        (WEDNESDAYS, "2026-12-23", "2026-12-30"),
        (_rhythm(**{"from": "monthday", "day": 5}), None, "2027-01-05"),
        (LAST_DAY, None, "2026-12-31"),
    ],
)
def test_a_new_routines_first_date(rhythm, last_done, expected):
    last = date.fromisoformat(last_done) if last_done else None
    assert dates.first_next(rhythm, last, TUESDAY) == date.fromisoformat(expected)


def test_a_late_tick_counts_from_the_tick():
    late = _routine(TWO_WEEKS, "2026-12-20", date(2026, 12, 6))
    after = dates.done(late, TUESDAY)
    assert (after.last_done, after.next, after.gaps) == (TUESDAY, date(2027, 1, 12), [23])


def test_a_fixed_day_ticked_the_day_before_moves_a_whole_week():
    assert dates.done(_routine(WEDNESDAYS, "2026-12-30"), TUESDAY).next == date(2027, 1, 6)


def test_a_missed_fixed_day_ticked_late_is_next_on_its_coming_day():
    missed = _routine(WEDNESDAYS, "2026-12-16")
    assert dates.done(missed, date(2026, 12, 17)).next == date(2026, 12, 23)


def test_the_last_day_of_the_month_comes_back_to_the_31st():
    february = _routine(LAST_DAY, "2027-02-28")
    assert dates.done(february, date(2027, 2, 28)).next == date(2027, 3, 31)


def test_a_missed_fixed_day_stays_until_the_next_one_is_a_day_away():
    missed = _routine(WEDNESDAYS, "2026-12-23")
    assert dates.caught_up(missed, date(2026, 12, 28)).next == date(2026, 12, 23)
    assert dates.caught_up(missed, TUESDAY).next == date(2026, 12, 30)
    assert dates.caught_up(missed, date(2027, 2, 1)).next == date(2027, 1, 27)


def test_a_counted_routine_never_catches_up_by_itself():
    late = _routine(TWO_WEEKS, "2026-01-01")
    assert dates.caught_up(late, TUESDAY) == late


def test_a_second_tick_on_the_same_day_records_no_gap():
    once = dates.done(_routine(TWO_WEEKS, "2026-12-29", date(2026, 12, 15)), TUESDAY)
    assert dates.done(once, TUESDAY).gaps == [14]


def test_only_the_newest_gaps_are_kept():
    old = _routine(TWO_WEEKS, "2026-12-29", date(2026, 12, 28), range(1, 13))
    assert dates.done(old, TUESDAY).gaps == [*range(2, 13), 1]


@pytest.mark.parametrize(
    "act",
    [
        lambda r: dates.done(r, TUESDAY),
        lambda r: dates.skip(r, TUESDAY),
        lambda r: dates.later(r, date(2027, 1, 9)),
        dates.stop,
    ],
)
def test_an_undo_puts_back_the_exact_state(act):
    before = _routine(TWO_WEEKS, "2026-12-20", date(2026, 12, 6), [15, 13])
    assert dates.undo(act(before)) == before


def test_undoing_a_stop_keeps_the_tick_before_it_undoable():
    before = _routine(TWO_WEEKS, "2026-12-20", date(2026, 12, 6), [15])
    ticked = dates.done(before, TUESDAY)
    back = dates.undo(dates.stop(ticked))
    assert back == ticked
    assert dates.undo(back) == before


def test_a_skip_leaves_the_last_time_alone():
    skipped = dates.skip(_routine(WEDNESDAYS, "2026-12-30", date(2026, 12, 23), [7]), TUESDAY)
    assert (skipped.last_done, skipped.next, skipped.gaps) == (
        date(2026, 12, 23),
        date(2027, 1, 6),
        [7],
    )


def test_only_todays_tick_is_offered_back():
    before = _routine(TWO_WEEKS, "2026-12-29", date(2026, 12, 15))
    assert dates.ticked_today(dates.done(before, TUESDAY), TUESDAY)
    assert not dates.ticked_today(dates.done(before, TUESDAY), date(2026, 12, 30))
    assert not dates.ticked_today(dates.skip(before, TUESDAY), TUESDAY)
    assert not dates.ticked_today(before, TUESDAY)


def test_a_new_name_keeps_the_date_and_the_undo():
    put_off = dates.later(_routine(TWO_WEEKS, "2026-12-29", date(2026, 12, 15)), date(2027, 1, 9))
    renamed = dates.edited(put_off, "Sheets", TWO_WEEKS, date(2026, 12, 15), TUESDAY)
    assert (renamed.title, renamed.next, renamed.prev) == ("Sheets", put_off.next, put_off.prev)


def test_new_timing_sets_the_date_again_and_keeps_the_gaps():
    old = dates.done(_routine(TWO_WEEKS, "2026-12-29", date(2026, 12, 15)), TUESDAY)
    changed = dates.edited(old, "Bins", WEDNESDAYS, TUESDAY, TUESDAY)
    assert (changed.next, changed.gaps, changed.prev) == (date(2026, 12, 30), [14], None)


@pytest.mark.parametrize(
    "bad",
    [
        {"from": "done", "every": 0, "unit": "weeks"},
        {"from": "done", "every": 1000, "unit": "weeks"},
        {"from": "done", "every": 1, "unit": "years"},
        {"from": "weekday", "weekday": 7},
        {"from": "monthday", "day": 32},
        {"from": "weekday", "weekday": 1, "day": 2},
        {"from": "never"},
        {},
    ],
)
def test_a_bad_rhythm_is_refused(bad):
    with pytest.raises(ValidationError):
        RHYTHM.validate_python(bad)
