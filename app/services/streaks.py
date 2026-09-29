"""Attendance streaks and schedule-day visit counts for athletes."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import ScheduleDay, SessionStatus, WorkoutSession


async def _schedule_weekdays(
    session: AsyncSession, crew_id: int | None
) -> set[int]:
    if crew_id is None:
        return set()
    rows = (
        await session.execute(
            select(ScheduleDay.weekday).where(ScheduleDay.crew_id == crew_id)
        )
    ).scalars().all()
    return {int(w) for w in rows}


async def attendance_streak(
    session: AsyncSession,
    *,
    user_id: int,
    crew_id: int | None,
    today: date | None = None,
) -> int:
    """Consecutive scheduled training days (looking back) with a finished session.

    If today is a schedule day and not logged yet, streak still counts previous days.
    Never walks before bot epoch.
    """
    from app.services.bot_epoch import clamp_since, get_bot_epoch_date

    settings = get_settings()
    today = today or datetime.now(ZoneInfo(settings.timezone)).date()
    epoch = await get_bot_epoch_date(session)
    weekdays = await _schedule_weekdays(session, crew_id)
    if not weekdays:
        # Fall back: any finished session day counts
        weekdays = set(range(7))

    lookback_from = clamp_since(today - timedelta(days=90), epoch)
    finished_dates = set(
        (
            await session.execute(
                select(WorkoutSession.session_date).where(
                    WorkoutSession.user_id == user_id,
                    WorkoutSession.status == SessionStatus.finished,
                    WorkoutSession.session_date >= lookback_from,
                )
            )
        )
        .scalars()
        .all()
    )
    if not finished_dates:
        return 0

    streak = 0
    d = today
    # If today is schedule day and not finished, start from yesterday
    if d.weekday() in weekdays and d not in finished_dates:
        d = d - timedelta(days=1)

    for _ in range(90):
        if d < epoch:
            break
        if d.weekday() not in weekdays:
            d -= timedelta(days=1)
            continue
        if d in finished_dates:
            streak += 1
            d -= timedelta(days=1)
            continue
        break
    return streak


async def week_attendance_count(
    session: AsyncSession,
    *,
    user_id: int,
    crew_id: int | None,
    today: date | None = None,
) -> tuple[int, int]:
    """(logged_schedule_days, expected_schedule_days) in current Mon–today week."""
    from app.services.bot_epoch import clamp_since, get_bot_epoch_date

    settings = get_settings()
    today = today or datetime.now(ZoneInfo(settings.timezone)).date()
    epoch = await get_bot_epoch_date(session)
    week_start = clamp_since(today - timedelta(days=today.weekday()), epoch)
    weekdays = await _schedule_weekdays(session, crew_id)

    expected = 0
    d = week_start
    while d <= today:
        if not weekdays or d.weekday() in weekdays:
            if weekdays:
                expected += 1
        d += timedelta(days=1)

    if not weekdays:
        # count finished days this week
        finished = set(
            (
                await session.execute(
                    select(WorkoutSession.session_date).where(
                        WorkoutSession.user_id == user_id,
                        WorkoutSession.status == SessionStatus.finished,
                        WorkoutSession.session_date >= week_start,
                        WorkoutSession.session_date <= today,
                    )
                )
            )
            .scalars()
            .all()
        )
        return len(finished), max(len(finished), 1)

    finished = set(
        (
            await session.execute(
                select(WorkoutSession.session_date).where(
                    WorkoutSession.user_id == user_id,
                    WorkoutSession.status == SessionStatus.finished,
                    WorkoutSession.session_date >= week_start,
                    WorkoutSession.session_date <= today,
                )
            )
        )
        .scalars()
        .all()
    )
    logged = sum(1 for d in finished if d.weekday() in weekdays)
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
    scheduled: int
    logged: int
    finished: int
    streak: int

    @property
    def pct(self) -> float | None:
        if self.scheduled <= 0:
            return None
        return 100.0 * self.logged / self.scheduled


ATTEND_WINDOW_DAYS = 28


async def collect_attendance_ranks(
    session: AsyncSession,
    *,
    crew_id: int | None,
    window_days: int = ATTEND_WINDOW_DAYS,
    today: date | None = None,
) -> list[AttendanceRankRow]:
    """Crew (or all) onboarded athletes ranked by schedule attendance."""
    from app.db.models import User
    from app.services.bot_epoch import (
        clamp_since,
        get_bot_epoch_date,
        user_join_date,
    )
    from app.services.crew import crew_member_user_ids

    settings = get_settings()
    today = today or datetime.now(ZoneInfo(settings.timezone)).date()
    epoch = await get_bot_epoch_date(session)
    since = clamp_since(today - timedelta(days=window_days - 1), epoch)

    q = select(User).where(User.onboarding_done.is_(True))
    users = list((await session.execute(q)).scalars().all())
    if crew_id is not None:
        allowed = await crew_member_user_ids(session, crew_id)
        users = [u for u in users if u.id in allowed]
    if not users:
        return []

    # Schedule weekdays: for a specific crew use that; else per-user active crew.
    crew_weekdays: dict[int | None, set[int]] = {}
    if crew_id is not None:
        crew_weekdays[crew_id] = await _schedule_weekdays(session, crew_id)

    user_ids = [u.id for u in users]
    finished_rows = (
        await session.execute(
            select(WorkoutSession.user_id, WorkoutSession.session_date).where(
                WorkoutSession.user_id.in_(user_ids),
                WorkoutSession.status == SessionStatus.finished,
                WorkoutSession.session_date >= since,
                WorkoutSession.session_date <= today,
            )
        )
    ).all()
    by_user_dates: dict[int, set[date]] = {uid: set() for uid in user_ids}
    for uid, d in finished_rows:
        by_user_dates.setdefault(int(uid), set()).add(d)

    # Streaks need a bit more history (still ≥ epoch)
    streak_since = clamp_since(today - timedelta(days=90), epoch)
    streak_rows = (
        await session.execute(
            select(WorkoutSession.user_id, WorkoutSession.session_date).where(
                WorkoutSession.user_id.in_(user_ids),
                WorkoutSession.status == SessionStatus.finished,
                WorkoutSession.session_date >= streak_since,
                WorkoutSession.session_date <= today,
            )
        )
    ).all()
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
            scheduled = 0
            logged = 0
            d = user_from
            while d <= today:
                if d.weekday() in weekdays:
                    scheduled += 1
                    if d in dates:
                        logged += 1
                d += timedelta(days=1)
        else:
            scheduled = 0
            logged = finished_n
        streak = _streak_from_dates(
            streak_dates.get(uid, set()),
            weekdays or set(range(7)),
            today,
            floor=epoch,
        )
        if finished_n == 0 and scheduled == 0:
            continue
        out.append(
            AttendanceRankRow(
                user_id=uid,
                code=u.short_code or "?",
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
            (r.code or "").lower(),
        )
    )
    return out


def _streak_from_dates(
    finished_dates: set[date],
    weekdays: set[int],
    today: date,
    *,
    floor: date | None = None,
) -> int:
    if not finished_dates:
        return 0
    streak = 0
    d = today
    if d.weekday() in weekdays and d not in finished_dates:
        d = d - timedelta(days=1)
    for _ in range(90):
        if floor is not None and d < floor:
            break
        if d.weekday() not in weekdays:
            d -= timedelta(days=1)
            continue
        if d in finished_dates:
            streak += 1
            d -= timedelta(days=1)
            continue
        break
    return streak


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
        key=lambda r: (-r.streak, (r.code or "").lower()),
    )
    streak_line_txt = " · ".join(
        f"<b>{ui.esc(r.code)}</b> ×{r.streak}" for r in streak_sorted[:8]
    )

    lines.append("")
    lines.append("👑 <b>Короли</b> <i>(текущая серия по расписанию)</i>")
    lines.append(streak_line_txt or "—")
    lines.append("")
    lines.append(
        "<i>Сортировка: % явки по дням с шаблоном → визиты → серия. "
        "Счёт только с запуска бота / даты входа в бота — раньше не считаем. "
        "Без шаблона — по числу тренировок.</i>"
    )
    return "\n".join(lines)


def _attend_line(r: AttendanceRankRow, ui: Any) -> str:
    code = ui.esc(r.code)
    if r.scheduled > 0:
        pct = r.pct if r.pct is not None else 0.0
        core = (
            f"<b>{code}</b> — <code>{r.logged}/{r.scheduled}</code> "
            f"(<code>{pct:.0f}%</code>)"
        )
    else:
        core = f"<b>{code}</b> — <code>{r.finished}</code> трен."
    if r.streak > 0:
        core += f" · {ui.ICO_FIRE}{r.streak}"
    return core
