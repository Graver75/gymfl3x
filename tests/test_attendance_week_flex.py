"""Same-week makeup + empty-session exclusion for attendance."""

from datetime import date

from app.services.streaks import (
    cover_schedule_days,
    iter_schedule_dates,
    week_flex_counts,
    _streak_from_covered,
    _streak_from_dates,
)


def test_sat_to_sun_reschedule_covers_saturday():
    # ISO week: Mon 2026-10-05 … Sun 2026-10-11; Sat=10, Sun=11
    scheduled = [date(2026, 10, 10)]
    sessions = {date(2026, 10, 11)}
    covered = cover_schedule_days(scheduled, sessions)
    assert covered == {date(2026, 10, 10)}
    logged, expected = week_flex_counts(scheduled, sessions)
    assert (logged, expected) == (1, 1)


def test_miss_without_makeup():
    scheduled = [date(2026, 10, 10)]
    sessions: set[date] = set()
    assert week_flex_counts(scheduled, sessions) == (0, 1)


def test_exact_day_preferred_over_extra():
    scheduled = [date(2026, 10, 10)]
    sessions = {date(2026, 10, 10), date(2026, 10, 11)}
    logged, expected = week_flex_counts(scheduled, sessions)
    assert (logged, expected) == (1, 1)


def test_one_visit_covers_one_of_two_slots_latest_first():
    # Mon + Wed schedule; only Friday session → covers Wed
    scheduled = [date(2026, 10, 5), date(2026, 10, 7)]
    sessions = {date(2026, 10, 9)}
    covered = cover_schedule_days(scheduled, sessions)
    assert covered == {date(2026, 10, 7)}
    assert week_flex_counts(scheduled, sessions) == (1, 2)


def test_cross_week_does_not_cover():
    # Sat of week N, Sun of week N+1 — different ISO weeks
    scheduled = [date(2026, 10, 10)]  # Sat week 41
    sessions = {date(2026, 10, 12)}  # Mon week 42
    assert week_flex_counts(scheduled, sessions) == (0, 1)


def test_streak_with_week_flex_makeup():
    weekdays = {5}  # Saturday only
    # Three Saturdays: Oct 3, 10, 17 — makeup on Sundays for last two
    today = date(2026, 10, 18)  # Sunday after Oct 17 Sat
    sessions = {
        date(2026, 10, 3),
        date(2026, 10, 11),  # covers Sat Oct 10
        date(2026, 10, 18),  # covers Sat Oct 17
    }
    start = date(2026, 9, 1)
    scheduled = iter_schedule_dates(weekdays=weekdays, start=start, end=today)
    covered = cover_schedule_days(scheduled, sessions)
    streak = _streak_from_covered(covered, weekdays, today, floor=start)
    assert streak == 3


def test_streak_breaks_on_real_miss():
    weekdays = {5}
    today = date(2026, 10, 18)
    sessions = {
        date(2026, 10, 18),  # covers Oct 17
        # Oct 10 missed, no makeup
        date(2026, 10, 3),
    }
    start = date(2026, 9, 1)
    streak = _streak_from_dates(sessions, weekdays, today, floor=start)
    assert streak == 1


def test_iter_schedule_dates():
    days = iter_schedule_dates(
        weekdays={0, 2},  # Mon, Wed
        start=date(2026, 10, 5),
        end=date(2026, 10, 11),
    )
    assert days == [
        date(2026, 10, 5),
        date(2026, 10, 7),
    ]
