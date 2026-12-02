"""Attendance streaks and schedule-day visit counts for athletes."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Iterable

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.clock import today_in_bot_tz
from app.db.models import SessionSet, SessionStatus, WorkoutSession


def _iso_week(d: date) -> tuple[int, int]:
    iso = d.isocalendar()
    return (int(iso.year), int(iso.week))


def iter_schedule_dates(
    *,
    weekdays: set[int],
    start: date,
    end: date,
) -> list[date]:
    """Calendar days in [start, end] that fall on schedule weekdays."""
    if not weekdays or start > end:
        return []
    out: list[date] = []
    d = start
    while d <= end:
        if d.weekday() in weekdays:
            out.append(d)
        d += timedelta(days=1)
    return out


def cover_schedule_map(
    scheduled: Iterable[date],
    session_dates: Iterable[date],
) -> tuple[set[date], dict[date, date], dict[date, date]]:
    """Coverage plus visit pairing.

    Returns (covered slots, exact {slot: visit}, makeup {slot: visit}).
    Exact day matches first; leftover visits in the ISO week cover remaining
    slots latest-first (Sat→Sun makeup covers Saturday). Leftover visits are
    also taken latest-first so the pairing is deterministic.
    """
    by_week_slots: dict[tuple[int, int], list[date]] = defaultdict(list)
    by_week_visits: dict[tuple[int, int], set[date]] = defaultdict(set)
    for d in scheduled:
        by_week_slots[_iso_week(d)].append(d)
    for d in session_dates:
        by_week_visits[_iso_week(d)].add(d)

    covered: set[date] = set()
    exact: dict[date, date] = {}
    makeup: dict[date, date] = {}
    for wk, slots in by_week_slots.items():
        visits = set(by_week_visits.get(wk, set()))
        remaining: list[date] = []
        for d in sorted(slots):
            if d in visits:
                covered.add(d)
                exact[d] = d
                visits.discard(d)
            else:
                remaining.append(d)
        leftover = sorted(visits, reverse=True)
        for d in sorted(remaining, reverse=True):
            if not leftover:
                break
            visit = leftover.pop(0)
            makeup[d] = visit
            covered.add(d)
    return covered, exact, makeup


def cover_schedule_days(
    scheduled: Iterable[date],
    session_dates: Iterable[date],
) -> set[date]:
    """Which schedule days count as attended (same-week reschedule allowed)."""
    covered, _, _ = cover_schedule_map(scheduled, session_dates)
    return covered


def week_flex_counts(
    scheduled: Iterable[date],
    session_dates: Iterable[date],
    *,
    today: date | None = None,
    skip_open_today: bool = False,
) -> tuple[int, int]:
    """(logged, scheduled) with same-week makeup.

    If skip_open_today and today is a still-uncovered schedule slot, that
    slot is omitted from the expected count (not treated as a miss).
    """
    sched_list = list(scheduled)
    if not sched_list:
        return 0, 0
    covered = cover_schedule_days(sched_list, session_dates)
    expected = list(sched_list)
    if (
        skip_open_today
        and today is not None
        and today in expected
        and today not in covered
    ):
        expected = [d for d in expected if d != today]
    return len(covered), len(expected)


def describe_schedule_coverage(
    scheduled: Iterable[date],
    session_dates: Iterable[date],
    *,
    today: date | None = None,
) -> dict[str, object]:
    """Slot/visit/makeup dates for the coach snapshot.

    Today's uncovered schedule slot is status 'not_logged_yet', not 'missed'.
    """
    sched_list = list(scheduled)
    visits = sorted(set(session_dates))
    covered, exact, makeup = cover_schedule_map(sched_list, visits)
    slots: list[dict[str, str]] = []
    missed: list[str] = []
    today_open: str | None = None
    for d in sched_list:
        item: dict[str, str] = {"date": d.isoformat()}
        if today is not None and d == today and d not in covered:
            item["status"] = "not_logged_yet"
            today_open = d.isoformat()
        elif d in exact:
            item["status"] = "logged"
            item["visit"] = exact[d].isoformat()
        elif d in makeup:
            item["status"] = "makeup"
            item["visit"] = makeup[d].isoformat()
        else:
            item["status"] = "missed"
            missed.append(d.isoformat())
        slots.append(item)
    return {
        "slots": slots,
        "visits": [d.isoformat() for d in visits],
        "missed": missed,
        "today_open": today_open,
    }


def _session_has_sets():
    return exists().where(SessionSet.session_id == WorkoutSession.id)


async def _schedule_weekdays(
    session: AsyncSession, crew_id: int | None
) -> set[int]:
    """Weekday slots for streaks.

    Rotation programs use reminder weekdays when those are set. Otherwise the
    stored weekday map stays, so a rotation does not turn attendance into a
    seven-day obligation. Weekday programs are unchanged.
    """
    from app.services.rotation import adherence_weekdays

    return await adherence_weekdays(session, crew_id)


async def _finished_dates_with_sets(
    session: AsyncSession,
    *,
    user_id: int | None = None,
    user_ids: list[int] | None = None,
    since: date,
    until: date,
) -> list[tuple[int, date]]:
    """Finished sessions that have at least one logged set (closed exercise)."""
    q = select(WorkoutSession.user_id, WorkoutSession.session_date).where(
        WorkoutSession.status == SessionStatus.finished,
        WorkoutSession.session_date >= since,
        WorkoutSession.session_date <= until,
        _session_has_sets(),
    )
    if user_id is not None:
        q = q.where(WorkoutSession.user_id == user_id)
    if user_ids is not None:
        if not user_ids:
            return []
        q = q.where(WorkoutSession.user_id.in_(user_ids))
    return list((await session.execute(q)).all())


async def attendance_streak(
    session: AsyncSession,
    *,
    user_id: int,
    crew_id: int | None,
    today: date | None = None,
) -> int:
    """Consecutive scheduled days (looking back) covered by a real session.

    Same-week reschedule counts; empty finished sessions do not.
    If today is a schedule day and not covered yet, streak still counts previous days.
    Never walks before bot epoch.
    """
    from app.services.bot_epoch import clamp_since, get_bot_epoch_date

    today = today or today_in_bot_tz()
    epoch = await get_bot_epoch_date(session)
    weekdays = await _schedule_weekdays(session, crew_id)
    if not weekdays:
        weekdays = set(range(7))

    lookback_from = clamp_since(today - timedelta(days=90), epoch)
    rows = await _finished_dates_with_sets(
        session, user_id=user_id, since=lookback_from, until=today
    )
    finished_dates = {d for _, d in rows}
    if not finished_dates:
        return 0

    scheduled = iter_schedule_dates(
        weekdays=weekdays, start=lookback_from, end=today
    )
    covered = cover_schedule_days(scheduled, finished_dates)
    return _streak_from_covered(covered, weekdays, today, floor=epoch)


async def week_attendance_count(
    session: AsyncSession,
    *,
    user_id: int,
    crew_id: int | None,
    today: date | None = None,
) -> tuple[int, int]:
    """(logged_schedule_days, expected_schedule_days) in current Mon–today week.

    Makeup within the same ISO week counts; empty sessions ignored.
    """
    from app.services.bot_epoch import clamp_since, get_bot_epoch_date

    today = today or today_in_bot_tz()
    epoch = await get_bot_epoch_date(session)
    week_start = clamp_since(today - timedelta(days=today.weekday()), epoch)
    weekdays = await _schedule_weekdays(session, crew_id)

    rows = await _finished_dates_with_sets(
        session, user_id=user_id, since=week_start, until=today
    )
    finished = {d for _, d in rows}

    if not weekdays:
        return len(finished), max(len(finished), 1)

    scheduled = iter_schedule_dates(
        weekdays=weekdays, start=week_start, end=today
    )
    logged, expected = week_flex_counts(
        scheduled, finished, today=today, skip_open_today=True
    )
    return logged, expected


def streak_line(streak: int) -> str | None:
    if streak <= 0:
        return None
    from app import ui_copy as ui

    return f"{ui.ICO_FIRE} Серия: {streak} тренировочных дн. подряд"


@dataclass(frozen=True)
class AttendanceRankRow:
    user_id: int
    code: str
    name: str
    scheduled: int
    logged: int
    finished: int
    streak: int

    @property
    def pct(self) -> float | None:
        if self.scheduled <= 0:
            return None
        return 100.0 * self.logged / self.scheduled

    @property
    def label(self) -> str:
        return (self.name or self.code or "?").strip()


ATTEND_WINDOW_DAYS = 28


async def collect_attendance_ranks(
    session: AsyncSession,
    *,
    crew_id: int | None,
    window_days: int = ATTEND_WINDOW_DAYS,
    today: date | None = None,
) -> list[AttendanceRankRow]:
    """Crew (or all) onboarded athletes ranked by schedule attendance.

    Same-week reschedule fills schedule slots; sessions without sets ignored.
    """
    from app.db.models import User
    from app.services.bot_epoch import (
        clamp_since,
        get_bot_epoch_date,
        user_join_date,
    )
    from app.services.crew import crew_member_user_ids

    today = today or today_in_bot_tz()
    epoch = await get_bot_epoch_date(session)
    since = clamp_since(today - timedelta(days=window_days - 1), epoch)

    q = select(User).where(User.onboarding_done.is_(True))
    users = list((await session.execute(q)).scalars().all())
    if crew_id is not None:
        allowed = await crew_member_user_ids(session, crew_id)
        users = [u for u in users if u.id in allowed]
    if not users:
        return []

    crew_weekdays: dict[int | None, set[int]] = {}
    if crew_id is not None:
        crew_weekdays[crew_id] = await _schedule_weekdays(session, crew_id)

    user_ids = [u.id for u in users]
    finished_rows = await _finished_dates_with_sets(
        session, user_ids=user_ids, since=since, until=today
    )
    by_user_dates: dict[int, set[date]] = {uid: set() for uid in user_ids}
    for uid, d in finished_rows:
        by_user_dates.setdefault(int(uid), set()).add(d)

    streak_since = clamp_since(today - timedelta(days=90), epoch)
    streak_rows = await _finished_dates_with_sets(
        session, user_ids=user_ids, since=streak_since, until=today
    )
    streak_dates: dict[int, set[date]] = {uid: set() for uid in user_ids}
    for uid, d in streak_rows:
        streak_dates.setdefault(int(uid), set()).add(d)

    out: list[AttendanceRankRow] = []
    for u in users:
        uid = u.id
        own_crew = crew_id if crew_id is not None else u.active_crew_id
        if own_crew not in crew_weekdays:
            crew_weekdays[own_crew] = await _schedule_weekdays(session, own_crew)
        weekdays = crew_weekdays[own_crew]
        dates = by_user_dates.get(uid, set())
        finished_n = len(dates)
        user_from = clamp_since(since, epoch, user_join_date(u))
        if weekdays:
            scheduled_dates = iter_schedule_dates(
                weekdays=weekdays, start=user_from, end=today
            )
            logged, scheduled = week_flex_counts(
                scheduled_dates, dates, today=today, skip_open_today=True
            )
            streak_sched = iter_schedule_dates(
                weekdays=weekdays, start=streak_since, end=today
            )
            streak_covered = cover_schedule_days(
                streak_sched, streak_dates.get(uid, set())
            )
            streak = _streak_from_covered(
                streak_covered, weekdays, today, floor=epoch
            )
        else:
            scheduled = 0
            logged = finished_n
            streak = _streak_from_covered(
                dates,
                set(range(7)),
                today,
                floor=epoch,
            )
        if finished_n == 0 and scheduled == 0:
            continue
        out.append(
            AttendanceRankRow(
                user_id=uid,
                code=u.short_code or "?",
                name=(u.display_name or u.short_code or "?").strip(),
                scheduled=scheduled,
                logged=logged,
                finished=finished_n,
                streak=streak,
            )
        )

    out.sort(
        key=lambda r: (
            -(r.pct if r.pct is not None else -1.0),
            -r.logged,
            -r.finished,
            -r.streak,
            (r.label or "").lower(),
        )
    )
    return out


def _streak_from_covered(
    covered: set[date],
    weekdays: set[int],
    today: date,
    *,
    floor: date | None = None,
) -> int:
    """Walk schedule days backwards; covered days (incl. week-flex) keep the streak."""
    if not covered:
        return 0
    streak = 0
    d = today
    if d.weekday() in weekdays and d not in covered:
        d = d - timedelta(days=1)
    for _ in range(90):
        if floor is not None and d < floor:
            break
        if d.weekday() not in weekdays:
            d -= timedelta(days=1)
            continue
        if d in covered:
            streak += 1
            d -= timedelta(days=1)
            continue
        break
    return streak


# Back-compat alias used by older call sites / tests
def _streak_from_dates(
    finished_dates: set[date],
    weekdays: set[int],
    today: date,
    *,
    floor: date | None = None,
) -> int:
    if not weekdays:
        weekdays = set(range(7))
    start = (floor or (today - timedelta(days=90)))
    scheduled = iter_schedule_dates(weekdays=weekdays, start=start, end=today)
    covered = cover_schedule_days(scheduled, finished_dates)
    return _streak_from_covered(covered, weekdays, today, floor=floor)


def format_ranks_attendance(
    rows: list[AttendanceRankRow],
    *,
    viewer_id: int,
    window_days: int = ATTEND_WINDOW_DAYS,
) -> str:
    """Same layout as ×BW / absolute: общий топ + короли (серии)."""
    from app import ui_copy as ui

    if not rows:
        return (
            "📅 <b>Рейтинг · посещаемость</b>\n\n"
            "Пока некого сравнивать — нужны тренировки по расписанию."
        )

    perfect = sum(
        1 for r in rows if r.scheduled > 0 and r.logged >= r.scheduled
    )
    lines = [
        "📅 <b>Рейтинг · посещаемость</b>",
        f"Участников: <b>{len(rows)}</b> · окно до <b>{window_days}</b> дн."
        f" · 100%: <b>{perfect}</b>",
        "",
        "🏆 <b>Общий топ</b>",
    ]
    for i, r in enumerate(rows, 1):
        you = "  <i>«ты»</i>" if r.user_id == viewer_id else ""
        lines.append(f"{i}. {_attend_line(r, ui)}{you}")

    streak_sorted = sorted(
        (r for r in rows if r.streak > 0),
        key=lambda r: (-r.streak, (r.label or "").lower()),
    )
    streak_line_txt = " · ".join(
        f"<b>{ui.esc(r.label)}</b> ×{r.streak}" for r in streak_sorted[:8]
    )

    lines.append("")
    lines.append("👑 <b>Короли</b> <i>(текущая серия по расписанию)</i>")
    lines.append(streak_line_txt or "—")
    lines.append("")
    lines.append(
        "<i>Сортировка: % явки по слотам расписания → визиты → серия. "
        "Перенос в рамках недели (сб→вс) не прогул. "
        "Пустые сессии без подходов не считаем. "
        "Счёт только с запуска бота / даты входа в бота. "
        "Без шаблона — по числу тренировок.</i>"
    )
    return "\n".join(lines)


def _attend_line(r: AttendanceRankRow, ui: Any) -> str:
    label = ui.esc(r.label)
    if r.scheduled > 0:
        pct = r.pct if r.pct is not None else 0.0
        core = (
            f"<b>{label}</b> — <code>{r.logged}/{r.scheduled}</code> "
            f"(<code>{pct:.0f}%</code>)"
        )
    else:
        core = f"<b>{label}</b> — <code>{r.finished}</code> трен."
    if r.streak > 0:
        core += f" · {ui.ICO_FIRE}{r.streak}"
    return core
