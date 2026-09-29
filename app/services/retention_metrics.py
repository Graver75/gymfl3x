"""Athlete retention KPIs for admin card (readable HTML, not raw SQL)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import ui_copy as ui
from app.config import get_settings
from app.db.models import (
    Crew,
    CrewMember,
    ScheduleDay,
    SessionStatus,
    User,
    UserActionLog,
    WorkoutSession,
)


# Success thresholds (shown on the card)
GOAL_COMPLETION = 0.70
GOAL_CREW_DENSITY = 0.50
GOAL_NUDGE_CONVERT = 0.25


@dataclass
class Criterion:
    key: str
    label: str
    status: str  # ok | warn | bad | track
    fact: str
    goal: str
    value: float | None = None


def _pct(n: int, d: int) -> float | None:
    if d <= 0:
        return None
    return n / d


def _fmt_pct(p: float | None) -> str:
    if p is None:
        return "—"
    return f"{p * 100:.0f}%".replace(".", ",")


def _status_icon(status: str) -> str:
    return {"ok": "✅", "warn": "⚠️", "bad": "❌", "track": "📌"}.get(status, "·")


def _cmp_goal(value: float | None, goal: float, *, higher_better: bool = True) -> str:
    if value is None:
        return "track"
    if higher_better:
        if value >= goal:
            return "ok"
        if value >= goal * 0.85:
            return "warn"
        return "bad"
    # lower better (abandoned)
    if value <= goal:
        return "ok"
    if value <= goal * 1.25:
        return "warn"
    return "bad"


async def _user_ids_for_scope(
    session: AsyncSession, *, crew_id: int | None
) -> set[int] | None:
    """None = all onboarded; set = crew members."""
    if crew_id is None:
        return None
    rows = (
        await session.execute(
            select(CrewMember.user_id).where(CrewMember.crew_id == crew_id)
        )
    ).scalars().all()
    return {int(x) for x in rows}


async def compute_retention_metrics(
    session: AsyncSession,
    *,
    days: int = 7,
    crew_id: int | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    settings = get_settings()
    tz = ZoneInfo(settings.timezone)
    today = today or datetime.now(tz).date()
    days = 28 if days >= 28 else 7
    from app.services.bot_epoch import clamp_since, get_bot_epoch_date

    epoch = await get_bot_epoch_date(session)
    start = clamp_since(today - timedelta(days=days - 1), epoch)
    # Previous period also cannot start before bot epoch
    prev_end = start - timedelta(days=1)
    prev_start = clamp_since(prev_end - timedelta(days=days - 1), epoch)
    if prev_end < epoch:
        prev_start = epoch
        prev_end = epoch

    scope_ids = await _user_ids_for_scope(session, crew_id=crew_id)
    crew_name = "все"
    if crew_id is not None:
        crew = await session.get(Crew, crew_id)
        crew_name = crew.name if crew else f"#{crew_id}"

    # --- sessions in window ---
    sess_q = select(WorkoutSession).where(
        WorkoutSession.session_date >= start,
        WorkoutSession.session_date <= today,
    )
    if scope_ids is not None:
        if not scope_ids:
            return _empty_payload(days, crew_id, crew_name, start, today)
        sess_q = sess_q.where(WorkoutSession.user_id.in_(scope_ids))
    sessions = list((await session.execute(sess_q)).scalars().all())

    started = [s for s in sessions if s.status != SessionStatus.skipped]
    finished = [s for s in sessions if s.status == SessionStatus.finished]
    active_stale = [
        s
        for s in sessions
        if s.status == SessionStatus.active
        and s.started_at is not None
        and (
            (s.started_at if s.started_at.tzinfo else s.started_at.replace(tzinfo=tz))
            < datetime.now(tz) - timedelta(hours=24)
        )
    ]

    completion = _pct(len(finished), len(started))
    abandoned = _pct(len(active_stale), max(len(started), 1))

    # --- schedule adherence (athlete-days) ---
    sched_days = await _scheduled_days_in_range(
        session, start, today, crew_id=crew_id
    )
    users_q = select(User).where(User.onboarding_done.is_(True))
    if scope_ids is not None:
        users_q = users_q.where(User.id.in_(scope_ids))
    users = list((await session.execute(users_q)).scalars().all())

    expected_logs = 0
    actual_logs = 0
    for u in users:
        uid_crew = crew_id if crew_id is not None else u.active_crew_id
        if uid_crew is None:
            continue
        for d in sched_days.get(uid_crew, []):
            expected_logs += 1
            if any(
                s.user_id == u.id
                and s.session_date == d
                and s.status == SessionStatus.finished
                for s in finished
            ):
                actual_logs += 1
    adherence = _pct(actual_logs, expected_logs)

    # previous window adherence for WoW
    prev_sched = await _scheduled_days_in_range(
        session, prev_start, prev_end, crew_id=crew_id
    )
    prev_sess = list(
        (
            await session.execute(
                select(WorkoutSession).where(
                    WorkoutSession.session_date >= prev_start,
                    WorkoutSession.session_date <= prev_end,
                    WorkoutSession.status == SessionStatus.finished,
                    *(
                        [WorkoutSession.user_id.in_(scope_ids)]
                        if scope_ids is not None
                        else []
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    prev_expected = 0
    prev_actual = 0
    for u in users:
        uid_crew = crew_id if crew_id is not None else u.active_crew_id
        if uid_crew is None:
            continue
        for d in prev_sched.get(uid_crew, []):
            prev_expected += 1
            if any(s.user_id == u.id and s.session_date == d for s in prev_sess):
                prev_actual += 1
    prev_adherence = _pct(prev_actual, prev_expected)
    adherence_wow: str | None = None
    if adherence is not None and prev_adherence is not None:
        delta = (adherence - prev_adherence) * 100
        sign = "+" if delta >= 0 else ""
        adherence_wow = f"{sign}{delta:.0f} п.п."

    # --- crew density: scheduled days with ≥2 finishers ---
    density_ok = 0
    density_total = 0
    if crew_id is not None:
        crew_sched = sched_days.get(crew_id, [])
        for d in crew_sched:
            density_total += 1
            n = sum(1 for s in finished if s.session_date == d)
            if n >= 2:
                density_ok += 1
    else:
        # all group crews
        for cid, days_list in sched_days.items():
            for d in days_list:
                density_total += 1
                member_ids = await _user_ids_for_scope(session, crew_id=cid)
                n = sum(
                    1
                    for s in finished
                    if s.session_date == d
                    and (member_ids is None or s.user_id in member_ids)
                )
                if n >= 2:
                    density_ok += 1
    crew_density = _pct(density_ok, density_total)

    # --- D7 / D28 return among recently onboarded ---
    d7 = await _return_rate(session, today, horizon=7, scope_ids=scope_ids)
    d28 = await _return_rate(session, today, horizon=28, scope_ids=scope_ids)

    # --- nudge convert ---
    nudge_sent, nudge_converted = await _nudge_stats(
        session, start, today, scope_ids=scope_ids
    )
    nudge_rate = _pct(nudge_converted, nudge_sent)

    # morning open (only if any morning sent)
    morning_sent, morning_opened = await _morning_open_stats(
        session, start, today, scope_ids=scope_ids
    )
    morning_rate = _pct(morning_opened, morning_sent)

    criteria = _build_criteria(
        completion=completion,
        adherence=adherence,
        adherence_wow=adherence_wow,
        crew_density=crew_density,
        d7=d7,
        d28=d28,
        abandoned=abandoned,
        started_n=len(started),
        finished_n=len(finished),
        stale_n=len(active_stale),
        density_ok=density_ok,
        density_total=density_total,
        nudge_rate=nudge_rate,
        nudge_sent=nudge_sent,
        nudge_converted=nudge_converted,
        morning_rate=morning_rate,
        morning_sent=morning_sent,
        morning_opened=morning_opened,
    )
    verdict = _verdict(criteria)

    return {
        "days": days,
        "crew_id": crew_id,
        "crew_name": crew_name,
        "start": start.isoformat(),
        "end": today.isoformat(),
        "started_n": len(started),
        "finished_n": len(finished),
        "stale_n": len(active_stale),
        "completion": completion,
        "abandoned": abandoned,
        "adherence": adherence,
        "adherence_wow": adherence_wow,
        "expected_logs": expected_logs,
        "actual_logs": actual_logs,
        "crew_density": crew_density,
        "density_ok": density_ok,
        "density_total": density_total,
        "d7": d7,
        "d28": d28,
        "nudge_sent": nudge_sent,
        "nudge_converted": nudge_converted,
        "nudge_rate": nudge_rate,
        "morning_sent": morning_sent,
        "morning_opened": morning_opened,
        "morning_rate": morning_rate,
        "criteria": criteria,
        "verdict": verdict,
    }


def _empty_payload(
    days: int, crew_id: int | None, crew_name: str, start: date, today: date
) -> dict[str, Any]:
    criteria = [
        Criterion(
            "completion",
            "Доводят тренировку",
            "track",
            "нет данных",
            f"цель ≥{_fmt_pct(GOAL_COMPLETION)}",
        )
    ]
    return {
        "days": days,
        "crew_id": crew_id,
        "crew_name": crew_name,
        "start": start.isoformat(),
        "end": today.isoformat(),
        "started_n": 0,
        "finished_n": 0,
        "stale_n": 0,
        "completion": None,
        "abandoned": None,
        "adherence": None,
        "adherence_wow": None,
        "expected_logs": 0,
        "actual_logs": 0,
        "crew_density": None,
        "density_ok": 0,
        "density_total": 0,
        "d7": {"cohort": 0, "returned": 0, "rate": None},
        "d28": {"cohort": 0, "returned": 0, "rate": None},
        "nudge_sent": 0,
        "nudge_converted": 0,
        "nudge_rate": None,
        "morning_sent": 0,
        "morning_opened": 0,
        "morning_rate": None,
        "criteria": criteria,
        "verdict": {
            "label": "Мало данных",
            "why": "в тусовке пока никого",
        },
    }


async def _scheduled_days_in_range(
    session: AsyncSession,
    start: date,
    end: date,
    *,
    crew_id: int | None,
) -> dict[int, list[date]]:
    """Map crew_id -> list of dates that have a schedule template."""
    q = select(ScheduleDay)
    if crew_id is not None:
        q = q.where(ScheduleDay.crew_id == crew_id)
    rows = list((await session.execute(q)).scalars().all())
    by_crew: dict[int, set[int]] = {}
    for r in rows:
        if r.crew_id is None:
            continue
        by_crew.setdefault(int(r.crew_id), set()).add(int(r.weekday))

    out: dict[int, list[date]] = {}
    d = start
    while d <= end:
        wd = d.weekday()
        for cid, weekdays in by_crew.items():
            if wd in weekdays:
                out.setdefault(cid, []).append(d)
        d += timedelta(days=1)
    return out


async def _return_rate(
    session: AsyncSession,
    today: date,
    *,
    horizon: int,
    scope_ids: set[int] | None,
) -> dict[str, Any]:
    """Users onboarded (horizon+1 .. 2*horizon) days ago who logged again after day 1."""
    # Cohort: onboarded between today-(2h-1) and today-horizon
    # Simpler: users with onboarding.done action in [today-horizon*2, today-horizon]
    # who have a finished session on days 2..horizon after onboard date.
    from app.db.models import UserActionLog as UAL

    end_onboard = today - timedelta(days=horizon)
    start_onboard = today - timedelta(days=horizon * 2 - 1)
    start_dt = datetime.combine(start_onboard, datetime.min.time())
    end_dt = datetime.combine(end_onboard + timedelta(days=1), datetime.min.time())

    q = select(UAL).where(
        UAL.action == "onboarding.done",
        UAL.created_at >= start_dt,
        UAL.created_at < end_dt,
    )
    if scope_ids is not None:
        if not scope_ids:
            return {"cohort": 0, "returned": 0, "rate": None}
        q = q.where(UAL.user_id.in_(scope_ids))
    actions = list((await session.execute(q)).scalars().all())
    # fallback: users.created_at if no action logs
    if not actions:
        uq = select(User).where(
            User.onboarding_done.is_(True),
            User.created_at >= start_dt,
            User.created_at < end_dt,
        )
        if scope_ids is not None:
            uq = uq.where(User.id.in_(scope_ids))
        users = list((await session.execute(uq)).scalars().all())
        cohort_pairs = [
            (u.id, (u.created_at.date() if u.created_at else today)) for u in users
        ]
    else:
        cohort_pairs = []
        seen: set[int] = set()
        for a in actions:
            if a.user_id in seen:
                continue
            seen.add(a.user_id)
            od = a.created_at.date() if a.created_at else today
            cohort_pairs.append((a.user_id, od))

    returned = 0
    for uid, od in cohort_pairs:
        window_start = od + timedelta(days=1)
        window_end = od + timedelta(days=horizon)
        has = (
            await session.execute(
                select(func.count(WorkoutSession.id)).where(
                    WorkoutSession.user_id == uid,
                    WorkoutSession.status == SessionStatus.finished,
                    WorkoutSession.session_date >= window_start,
                    WorkoutSession.session_date <= window_end,
                )
            )
        ).scalar_one()
        if int(has or 0) > 0:
            returned += 1

    n = len(cohort_pairs)
    return {"cohort": n, "returned": returned, "rate": _pct(returned, n)}


async def _nudge_stats(
    session: AsyncSession,
    start: date,
    end: date,
    *,
    scope_ids: set[int] | None,
) -> tuple[int, int]:
    start_dt = datetime.combine(start, datetime.min.time())
    end_dt = datetime.combine(end + timedelta(days=1), datetime.min.time())
    q = select(UserActionLog).where(
        UserActionLog.action == "nudge.missing",
        UserActionLog.created_at >= start_dt,
        UserActionLog.created_at < end_dt,
    )
    if scope_ids is not None:
        if not scope_ids:
            return 0, 0
        q = q.where(UserActionLog.user_id.in_(scope_ids))
    nudges = list((await session.execute(q)).scalars().all())
    converted = 0
    for n in nudges:
        nd = n.created_at.date() if n.created_at else start
        has = (
            await session.execute(
                select(func.count(WorkoutSession.id)).where(
                    WorkoutSession.user_id == n.user_id,
                    WorkoutSession.status == SessionStatus.finished,
                    WorkoutSession.session_date == nd,
                )
            )
        ).scalar_one()
        if int(has or 0) > 0:
            converted += 1
    return len(nudges), converted


async def _morning_open_stats(
    session: AsyncSession,
    start: date,
    end: date,
    *,
    scope_ids: set[int] | None,
) -> tuple[int, int]:
    """Count morning.sent actions and same-day workout.start."""
    start_dt = datetime.combine(start, datetime.min.time())
    end_dt = datetime.combine(end + timedelta(days=1), datetime.min.time())
    q = select(UserActionLog).where(
        UserActionLog.action == "morning.sent",
        UserActionLog.created_at >= start_dt,
        UserActionLog.created_at < end_dt,
    )
    if scope_ids is not None:
        if not scope_ids:
            return 0, 0
        q = q.where(UserActionLog.user_id.in_(scope_ids))
    rows = list((await session.execute(q)).scalars().all())
    opened = 0
    for r in rows:
        rd = r.created_at.date() if r.created_at else start
        has = (
            await session.execute(
                select(func.count(UserActionLog.id)).where(
                    UserActionLog.user_id == r.user_id,
                    UserActionLog.action == "workout.start",
                    UserActionLog.created_at >= datetime.combine(rd, datetime.min.time()),
                    UserActionLog.created_at
                    < datetime.combine(rd + timedelta(days=1), datetime.min.time()),
                )
            )
        ).scalar_one()
        if int(has or 0) > 0:
            opened += 1
    return len(rows), opened


def _build_criteria(**kw: Any) -> list[Criterion]:
    completion = kw["completion"]
    adherence = kw["adherence"]
    adherence_wow = kw["adherence_wow"]
    crew_density = kw["crew_density"]
    d7 = kw["d7"]
    d28 = kw["d28"]
    abandoned = kw["abandoned"]
    started_n = kw["started_n"]
    stale_n = kw["stale_n"]
    nudge_rate = kw["nudge_rate"]
    nudge_sent = kw["nudge_sent"]
    morning_rate = kw["morning_rate"]
    morning_sent = kw["morning_sent"]

    out: list[Criterion] = []

    out.append(
        Criterion(
            "completion",
            "Доводят тренировку",
            _cmp_goal(completion, GOAL_COMPLETION) if started_n else "track",
            (
                f"{_fmt_pct(completion)} · {kw.get('finished_n', 0)}/{started_n}"
                if started_n
                else "нет стартов"
            ),
            f"цель ≥{_fmt_pct(GOAL_COMPLETION)}",
            completion,
        )
    )

    adh_status = "track"
    if adherence is not None:
        if adherence_wow and adherence_wow.startswith("+"):
            adh_status = "ok"
        elif adherence_wow and adherence_wow.startswith("-"):
            adh_status = "warn" if adherence >= 0.4 else "bad"
        else:
            adh_status = "ok" if adherence >= 0.5 else "warn"
    wow_part = f" · WoW {adherence_wow}" if adherence_wow else ""
    out.append(
        Criterion(
            "adherence",
            "Ходят по графику",
            adh_status,
            (
                f"{_fmt_pct(adherence)}{wow_part}"
                if adherence is not None
                else "нет дней в графике"
            ),
            "цель: рост к прошлому периоду",
            adherence,
        )
    )

    out.append(
        Criterion(
            "crew_density",
            "В сводке ≥2 человека",
            (
                _cmp_goal(crew_density, GOAL_CREW_DENSITY)
                if kw.get("density_total")
                else "track"
            ),
            (
                f"{_fmt_pct(crew_density)} · {kw.get('density_ok', 0)}/"
                f"{kw.get('density_total', 0)} дн"
                if kw.get("density_total")
                else "нет тренировочных дней"
            ),
            f"цель ≥{_fmt_pct(GOAL_CREW_DENSITY)} дней",
            crew_density,
        )
    )

    d7_rate = d7.get("rate")
    out.append(
        Criterion(
            "d7",
            "Вернулись за неделю",
            "track" if d7.get("cohort", 0) == 0 else ("ok" if (d7_rate or 0) >= 0.4 else "warn"),
            (
                f"{_fmt_pct(d7_rate)} · {d7.get('returned', 0)}/{d7.get('cohort', 0)}"
                if d7.get("cohort")
                else "когорта пуста"
            ),
            "трекаем → рост",
            d7_rate,
        )
    )

    d28_rate = d28.get("rate")
    out.append(
        Criterion(
            "d28",
            "Вернулись за месяц",
            "track" if d28.get("cohort", 0) == 0 else ("ok" if (d28_rate or 0) >= 0.3 else "warn"),
            (
                f"{_fmt_pct(d28_rate)} · {d28.get('returned', 0)}/{d28.get('cohort', 0)}"
                if d28.get("cohort")
                else "когорта пуста"
            ),
            "трекаем",
            d28_rate,
        )
    )

    # abandoned: lower is better; soft goal ≤15%
    out.append(
        Criterion(
            "abandoned",
            "Бросили сессию",
            (
                _cmp_goal(abandoned, 0.15, higher_better=False)
                if started_n
                else "track"
            ),
            (
                f"{_fmt_pct(abandoned)} · {stale_n} зависших"
                if started_n
                else "нет стартов"
            ),
            "цель ≤15%",
            abandoned,
        )
    )

    if nudge_sent > 0:
        out.append(
            Criterion(
                "nudge",
                "После напоминания залогировали",
                _cmp_goal(nudge_rate, GOAL_NUDGE_CONVERT),
                f"{_fmt_pct(nudge_rate)} · {kw.get('nudge_converted', 0)}/{nudge_sent}",
                f"цель ≥{_fmt_pct(GOAL_NUDGE_CONVERT)}",
                nudge_rate,
            )
        )

    if morning_sent > 0:
        out.append(
            Criterion(
                "morning",
                "Открыли после утра",
                "track",
                f"{_fmt_pct(morning_rate)} · {kw.get('morning_opened', 0)}/{morning_sent}",
                "справочно (opt-in)",
                morning_rate,
            )
        )

    return out


def _verdict(criteria: list[Criterion]) -> dict[str, str]:
    scored = [c for c in criteria if c.status in {"ok", "warn", "bad"}]
    if not scored:
        return {"label": "Мало данных", "why": "наберись логов за период"}
    bad = sum(1 for c in scored if c.status == "bad")
    warn = sum(1 for c in scored if c.status == "warn")
    ok = sum(1 for c in scored if c.status == "ok")
    if bad >= 2:
        worst = next(c for c in scored if c.status == "bad")
        return {"label": "Слабо", "why": worst.label.lower()}
    if bad == 1:
        worst = next(c for c in scored if c.status == "bad")
        return {"label": "Слабо", "why": worst.label.lower()}
    if ok >= len(scored) - 1 and warn <= 1:
        return {"label": "Норма", "why": "привычка держится"}
    if ok > warn:
        return {"label": "Растёт", "why": "больше зелёных критериев"}
    return {"label": "Норма", "why": "есть куда подтянуть"}


def format_retention_card_html(data: dict[str, Any]) -> str:
    days = int(data.get("days") or 7)
    crew_name = ui.esc(str(data.get("crew_name") or "все"))
    verdict = data.get("verdict") or {}
    v_label = ui.esc(str(verdict.get("label") or "—"))
    v_why = ui.esc(str(verdict.get("why") or ""))

    lines: list[str] = [
        f"📊 {ui.b('Retention')} · {days} дн · {crew_name}",
        f"{ui.b(v_label)} · {v_why}",
        "",
        f"{ui.b('Критерии успеха')}",
    ]

    criteria: list[Criterion] = list(data.get("criteria") or [])
    if not criteria:
        lines.append("<i>Пока нечего показать.</i>")
    for c in criteria:
        if isinstance(c, Criterion):
            icon = _status_icon(c.status)
            lines.append(
                f"{icon} {ui.esc(c.label)} · {ui.esc(c.fact)}\n"
                f"   <i>{ui.esc(c.goal)}</i>"
            )
        elif isinstance(c, dict):
            icon = _status_icon(str(c.get("status") or "track"))
            lines.append(
                f"{icon} {ui.esc(c.get('label'))} · {ui.esc(c.get('fact'))}\n"
                f"   <i>{ui.esc(c.get('goal'))}</i>"
            )

    lines.append("")
    lines.append(f"<i>{ui.b('Детали')}</i>")

    started = int(data.get("started_n") or 0)
    if started == 0 and int(data.get("expected_logs") or 0) == 0:
        lines.append("<i>За период почти нет логов и дней в графике.</i>")
    else:
        lines.append(
            f"<i>Привычка</i> — стартов {started}, "
            f"финишей {int(data.get('finished_n') or 0)}, "
            f"зависших &gt;24ч: {int(data.get('stale_n') or 0)}"
        )
        lines.append(
            f"<i>Тусовка</i> — дни с ≥2 логами: "
            f"{int(data.get('density_ok') or 0)}/"
            f"{int(data.get('density_total') or 0)}"
        )
        d7 = data.get("d7") or {}
        d28 = data.get("d28") or {}
        lines.append(
            f"<i>Возврат</i> — за неделю "
            f"{d7.get('returned', 0)}/{d7.get('cohort', 0)}, "
            f"за месяц {d28.get('returned', 0)}/{d28.get('cohort', 0)}"
        )
        if int(data.get("nudge_sent") or 0) > 0:
            lines.append(
                f"<i>Напоминания</i> — в тот же день залогировали "
                f"{int(data.get('nudge_converted') or 0)}/"
                f"{int(data.get('nudge_sent') or 0)}"
            )
        if int(data.get("morning_sent") or 0) > 0:
            lines.append(
                f"<i>Утро (opt-in)</i> — открыли тренировку "
                f"{int(data.get('morning_opened') or 0)}/"
                f"{int(data.get('morning_sent') or 0)}"
            )

    text = "\n".join(lines)
    if len(text) > 3900:
        # Keep verdict + criteria; trim details
        cut = text.find("<i><b>Детали</b></i>")
        if cut > 0:
            text = text[:cut].rstrip() + "\n\n<i>Детали сокращены — смени период.</i>"
        else:
            text = text[:3890] + "…"
    return text

