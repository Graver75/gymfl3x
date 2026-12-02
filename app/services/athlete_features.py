
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import (
    BodyWeightLog,
    ExerciseNoteLog,
    SessionSet,
    SessionStatus,
    User,
    UserExerciseState,
    UserExerciseWeekPlan,
    WorkoutSession,
)
from app.services.bot_epoch import (
    clamp_since,
    get_bot_epoch_date,
    user_join_date,
)
from app.services.clock import today_in_bot_tz
from app.services.reminders import get_template_for_weekday
from app.services.users import effective_experience_months

KG_FOLLOW_TOL = 0.5


def _iso(dt: datetime | date | None) -> str | None:
    if dt is None:
        return None
    if isinstance(dt, datetime):
        return dt.isoformat()
    return dt.isoformat()


def _rest_seconds(prev: datetime | None, cur: datetime | None) -> int | None:
    from app.services.timeutil import duration_seconds

    return duration_seconds(prev, cur)


def _followed_kg(actual: float | None, planned: float | None) -> bool | None:
    if actual is None or planned is None:
        return None
    try:
        return abs(float(actual) - float(planned)) <= KG_FOLLOW_TOL
    except (TypeError, ValueError):
        return None


def _followed_reps(actual: int | None, planned: int | None) -> bool | None:
    if actual is None or planned is None:
        return None
    try:
        return int(actual) == int(planned)
    except (TypeError, ValueError):
        return None


def _note_for_set(
    notes: list[Any],
    *,
    session_id: int | None,
    exercise_id: int | None,
    exercise_name: str | None,
) -> str | None:
    for n in reversed(notes):
        if getattr(n, "cleared", False):
            continue
        if session_id is not None and n.session_id == session_id:
            if exercise_id is not None and n.exercise_id == exercise_id:
                return (n.text or "").strip() or None
            if exercise_name and n.exercise_name == exercise_name:
                return (n.text or "").strip() or None
        if exercise_id is not None and n.exercise_id == exercise_id:
            text = (n.text or "").strip()
            if text:
                return text
    return None


def _ex_key(exercise_id: Any, exercise_name: str | None) -> str:
    if exercise_id is not None:
        return str(exercise_id)
    return exercise_name or "?"


def _calibration_counts(
    session_payloads: list[dict[str, Any]],
) -> dict[str, int]:
    """Finished sessions (in payload order) that include each exercise."""
    counts: dict[str, int] = {}
    for ws in session_payloads:
        seen: set[str] = set()
        for s in ws.get("sets") or []:
            key = _ex_key(s.get("exercise_id"), s.get("exercise_name"))
            if key in seen:
                continue
            seen.add(key)
            counts[key] = counts.get(key, 0) + 1
    return counts


def _sessions_done_before(
    session_payloads: list[dict[str, Any]],
    *,
    session_id: Any,
    ex_key: str,
) -> int:
    """How many prior finished sessions already had this exercise."""
    done = 0
    for ws in session_payloads:
        if ws.get("id") == session_id:
            break
        for s in ws.get("sets") or []:
            if _ex_key(s.get("exercise_id"), s.get("exercise_name")) == ex_key:
                done += 1
                break
    return done


def _build_plan_adherence(
    session_payloads: list[dict[str, Any]],
    notes: list[Any],
    *,
    calibration_required: int = 3,
) -> dict[str, Any]:
    """Aggregate planned vs actual; soft-handle calibration window per exercise."""
    by_ex: dict[str, dict[str, Any]] = {}
    deviations: list[dict[str, Any]] = []
    calibration_notes: list[dict[str, Any]] = []
    calibration_sets = 0
    required = max(1, int(calibration_required))

    for ws in session_payloads:
        sid = ws.get("id")
        for s in ws.get("sets") or []:
            pkg = s.get("planned_kg")
            preps = s.get("planned_reps")
            if pkg is None and preps is None:
                continue
            name = s.get("exercise_name") or "?"
            key = _ex_key(s.get("exercise_id"), name)
            prior = _sessions_done_before(
                session_payloads, session_id=sid, ex_key=key
            )
            calibrating = prior < required
            slot = by_ex.setdefault(
                key,
                {
                    "exercise_id": s.get("exercise_id"),
                    "exercise_name": name,
                    "sets_n": 0,
                    "with_plan_n": 0,
                    "followed_n": 0,
                    "deviated_n": 0,
                    "calibration_sets_n": 0,
                    "kg_deltas": [],
                    "reps_deltas": [],
                    "calibrating": False,
                    "calibration_done": 0,
                    "calibration_required": required,
                },
            )
            slot["sets_n"] += 1
            slot["with_plan_n"] += 1
            fk = s.get("followed_kg")
            fr = s.get("followed_reps")
            followed = True
            if fk is False or fr is False:
                followed = False
            elif fk is None and fr is None:
                followed = False

            note = _note_for_set(
                notes,
                session_id=sid if isinstance(sid, int) else None,
                exercise_id=s.get("exercise_id"),
                exercise_name=name,
            )
            fact_row: dict[str, Any] = {
                "ex": name,
                "n": s.get("set_number"),
                "planned": {"kg": pkg, "reps": preps},
                "actual": {"kg": s.get("weight"), "reps": s.get("reps")},
                "psrc": s.get("plan_source"),
                "date": ws.get("date"),
            }
            if note:
                fact_row["note"] = note[:120]

            if calibrating:
                slot["calibration_sets_n"] += 1
                calibration_sets += 1
                if not followed:
                    calibration_notes.append({**fact_row, "calibrating": True})
            elif followed:
                slot["followed_n"] += 1
            else:
                slot["deviated_n"] += 1
                deviations.append(fact_row)

            try:
                if pkg is not None and s.get("weight") is not None:
                    slot["kg_deltas"].append(float(s["weight"]) - float(pkg))
            except (TypeError, ValueError):
                pass
            try:
                if preps is not None and s.get("reps") is not None:
                    slot["reps_deltas"].append(int(s["reps"]) - int(preps))
            except (TypeError, ValueError):
                pass

    total_done = _calibration_counts(session_payloads)
    exercises: list[dict[str, Any]] = []
    for key, slot in by_ex.items():
        kg_d = slot.pop("kg_deltas")
        reps_d = slot.pop("reps_deltas")
        done = int(total_done.get(key, 0))
        slot["calibration_done"] = done
        slot["calibration_required"] = required
        slot["calibrating"] = done < required
        slot["avg_kg_delta"] = (
            round(sum(kg_d) / len(kg_d), 2) if kg_d else None
        )
        slot["avg_reps_delta"] = (
            round(sum(reps_d) / len(reps_d), 2) if reps_d else None
        )
        exercises.append(slot)

    return {
        "exercises": exercises,
        "deviations": deviations[-40:],
        "calibration_notes": calibration_notes[-40:],
        "calibration_sets": calibration_sets,
        "with_plan_sets": sum(e["with_plan_n"] for e in exercises),
        "followed_sets": sum(e["followed_n"] for e in exercises),
        "deviated_sets": sum(e["deviated_n"] for e in exercises),
    }


def _plan_calibration_block(
    session_payloads: list[dict[str, Any]],
    *,
    calibration_required: int,
) -> dict[str, Any]:
    required = max(1, int(calibration_required))
    counts = _calibration_counts(session_payloads)
    by_exercise: dict[str, Any] = {}
    for key, done in counts.items():
        by_exercise[key] = {
            "done": done,
            "required": required,
            "calibrating": done < required,
        }
    return {
        "sessions_required": required,
        "by_exercise": by_exercise,
    }


async def build_athlete_snapshot(
    session: AsyncSession,
    user_id: int,
    *,
    days: int = 60,
) -> dict[str, Any]:
    user = await session.get(User, user_id)
    if not user:
        return {"error": "user_not_found", "user_id": user_id}

    since = today_in_bot_tz() - timedelta(days=days - 1)
    epoch = await get_bot_epoch_date(session)
    join = user_join_date(user)
    since = clamp_since(since, epoch, join)
    result = await session.execute(
        select(WorkoutSession)
        .where(
            WorkoutSession.user_id == user_id,
            WorkoutSession.session_date >= since,
            WorkoutSession.status == SessionStatus.finished,
        )
        .options(
            selectinload(WorkoutSession.sets).selectinload(SessionSet.exercise),
            selectinload(WorkoutSession.template),
        )
        .order_by(WorkoutSession.session_date.asc(), WorkoutSession.id.asc())
    )
    sessions = list(result.scalars().all())

    bw = (
        await session.execute(
            select(BodyWeightLog)
            .where(BodyWeightLog.user_id == user_id)
            .order_by(BodyWeightLog.recorded_at.asc())
        )
    ).scalars().all()

    notes_raw = list(
        (
            await session.execute(
                select(ExerciseNoteLog)
                .where(
                    ExerciseNoteLog.user_id == user_id,
                    ExerciseNoteLog.created_at
                    >= datetime.combine(since, datetime.min.time()).replace(
                        tzinfo=timezone.utc
                    ),
                )
                .order_by(ExerciseNoteLog.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    finished_session_ids = set(
        (
            await session.execute(
                select(WorkoutSession.id).where(
                    WorkoutSession.user_id == user_id,
                    WorkoutSession.status == SessionStatus.finished,
                )
            )
        )
        .scalars()
        .all()
    )
    # AI must not see cleared notes or notes from non-finished sessions
    notes = [
        n
        for n in notes_raw
        if not bool(n.cleared)
        and (n.session_id is None or n.session_id in finished_session_ids)
    ]

    states = (
        await session.execute(
            select(UserExerciseState)
            .where(UserExerciseState.user_id == user_id)
            .options(selectinload(UserExerciseState.exercise))
        )
    ).scalars().all()

    from app.db.models import ExerciseArchive
    from app.data.muscle_groups import muscles_payload, parse_muscle_groups
    from app.services.archive import name_key
    from app.services.week_plan import monday_of, parse_sets_json, target_week_start

    archives = list(
        (await session.execute(select(ExerciseArchive))).scalars().all()
    )
    arch_machines: dict[str, str] = {
        a.name_key: a.machine_name for a in archives if a.machine_name
    }
    arch_pairs: dict[str, str] = {
        a.name_key: a.superset_pair_key for a in archives if a.superset_pair_key
    }
    arch_bw: dict[str, bool] = {
        a.name_key: True for a in archives if a.bodyweight and not getattr(a, "timed", False)
    }
    arch_timed: dict[str, bool] = {
        a.name_key: True for a in archives if getattr(a, "timed", False)
    }
    arch_muscles: dict[str, str] = {
        a.name_key: a.muscle_groups for a in archives if a.muscle_groups
    }

    session_payloads: list[dict[str, Any]] = []
    for ws in sessions:
        ordered = sorted(ws.sets, key=lambda s: (s.created_at or datetime.min, s.id))
        set_rows: list[dict[str, Any]] = []
        for s in ordered:
            machine = s.exercise.machine_name if s.exercise else None
            if not machine and s.exercise_name:
                machine = arch_machines.get(name_key(s.exercise_name))
            pair_key = (
                s.exercise.superset_pair_key
                if s.exercise and s.exercise.superset_pair_key
                else None
            )
            if not pair_key and s.exercise_name:
                pair_key = arch_pairs.get(name_key(s.exercise_name))
            is_bw = bool(s.exercise.bodyweight) if s.exercise else False
            is_timed_ex = bool(getattr(s.exercise, "timed", False)) if s.exercise else False
            if s.exercise is None and s.exercise_name:
                is_bw = bool(arch_bw.get(name_key(s.exercise_name)))
                is_timed_ex = bool(arch_timed.get(name_key(s.exercise_name)))
            if is_timed_ex:
                is_bw = False
            planned_kg = getattr(s, "planned_kg", None)
            planned_reps = getattr(s, "planned_reps", None)
            planned_rpe = getattr(s, "planned_rpe", None)
            plan_source = getattr(s, "plan_source", None)
            row: dict[str, Any] = {
                "exercise_id": s.exercise_id,
                "exercise_name": s.exercise_name,
                "machine_name": machine,
                "superset_pair_key": pair_key,
                "bodyweight": is_bw,
                "timed": is_timed_ex or bool(getattr(s, "duration_sec", None)),
                "set_number": s.set_number,
                "drop_index": s.drop_index,
                "reps": s.reps,
                "weight": s.weight,
                "sec": getattr(s, "duration_sec", None),
                "volume": s.volume,
                "difficulty": s.difficulty.value if s.difficulty else None,
                "rpe_1_10": s.rpe_1_10,
                "created_at": _iso(s.created_at),
                "rest_sec": getattr(s, "rest_sec", None),
                "set_finished_at": _iso(getattr(s, "set_finished_at", None)),
            }
            if planned_kg is not None or planned_reps is not None:
                row["planned_kg"] = planned_kg
                row["planned_reps"] = planned_reps
                row["planned_rpe"] = planned_rpe
                row["plan_source"] = plan_source
                row["followed_kg"] = _followed_kg(s.weight, planned_kg)
                row["followed_reps"] = _followed_reps(s.reps, planned_reps)
            set_rows.append(row)
        duration_sec = None
        if ws.started_at and ws.finished_at:
            duration_sec = _rest_seconds(ws.started_at, ws.finished_at)
        session_payloads.append(
            {
                "id": ws.id,
                "date": _iso(ws.session_date),
                "template_id": ws.template_id,
                "template_name": ws.template.name if ws.template else None,
                "status": ws.status.value,
                "started_at": _iso(ws.started_at),
                "finished_at": _iso(ws.finished_at),
                "duration_sec": duration_sec,
                "checkin": {
                    "energy_1_5": ws.energy_1_5,
                    "sleep_1_5": ws.sleep_1_5,
                    "pain_1_5": ws.pain_1_5,
                },
                "sets": set_rows,
            }
        )

    # Adherence vs schedule for the window (this user's crew only).
    # Same-week makeup allowed; empty finished sessions (no sets) ignored.
    from app.services.streaks import (
        describe_schedule_coverage,
        iter_schedule_dates,
        week_flex_counts,
    )

    crew_id = user.active_crew_id
    # Sessions with at least one closed exercise (logged set)
    real_sessions = [ws for ws in sessions if ws.sets]
    finished_dates = {ws.session_date for ws in real_sessions}
    today = today_in_bot_tz()
    count_from = clamp_since(since, epoch, join)

    weekdays: set[int] = set()
    d = count_from
    while d <= today:
        tpl = await get_template_for_weekday(session, d.weekday(), crew_id=crew_id)
        if tpl:
            weekdays.add(d.weekday())
        d += timedelta(days=1)

    scheduled_list = iter_schedule_dates(
        weekdays=weekdays, start=count_from, end=today
    )
    logged_on_schedule, scheduled_days = week_flex_counts(
        scheduled_list, finished_dates, today=today, skip_open_today=True
    )
    coverage = describe_schedule_coverage(
        scheduled_list, finished_dates, today=today
    )

    # Last 7 calendar days — real attendance for scolding "this week"
    last_7_since = clamp_since(today - timedelta(days=6), epoch, join)
    scheduled_7_list = iter_schedule_dates(
        weekdays=weekdays, start=last_7_since, end=today
    )
    logged_7, scheduled_7 = week_flex_counts(
        scheduled_7_list, finished_dates, today=today, skip_open_today=True
    )
    coverage_7 = describe_schedule_coverage(
        scheduled_7_list, finished_dates, today=today
    )
    finished_7 = sum(1 for d in finished_dates if last_7_since <= d <= today)

    first_session_date = min(finished_dates) if finished_dates else None
    logging_span_days = (
        (today - first_session_date).days + 1 if first_session_date else 0
    )
    finished_n = len(real_sessions)
    # Early logging: year-window scheduled_days ≠ invented year of skips
    sparse = finished_n < 8 or logging_span_days < 28

    # Attendance since first logged session (fair scolding window), still ≥ epoch
    since_log_sched = 0
    since_log_logged = 0
    coverage_since: dict = {"slots": [], "visits": [], "missed": [], "today_open": None}
    if first_session_date is not None:
        log_from = clamp_since(first_session_date, epoch, join)
        since_list = iter_schedule_dates(
            weekdays=weekdays, start=log_from, end=today
        )
        since_log_logged, since_log_sched = week_flex_counts(
            since_list, finished_dates, today=today, skip_open_today=True
        )
        coverage_since = describe_schedule_coverage(
            since_list, finished_dates, today=today
        )
   
    from app.services.plan_calibration import get_calibration_sessions

    calib_n = await get_calibration_sessions(session)
    plan_adherence = _build_plan_adherence(
        session_payloads, list(notes), calibration_required=calib_n
    )
    plan_calibration = _plan_calibration_block(
        session_payloads, calibration_required=calib_n
    )

    week_starts = {
        monday_of(today) - timedelta(days=7),
        monday_of(today),
        target_week_start(today),
    }
    week_plan_rows = (
        await session.execute(
            select(UserExerciseWeekPlan)
            .where(
                UserExerciseWeekPlan.user_id == user_id,
                UserExerciseWeekPlan.week_start.in_(sorted(week_starts)),
            )
            .options(selectinload(UserExerciseWeekPlan.exercise))
        )
    ).scalars().all()
    week_plans: list[dict[str, Any]] = []
    for plan in week_plan_rows:
        advice = (plan.advice or "").strip()
        week_plans.append(
            {
                "exercise_id": plan.exercise_id,
                "exercise_name": plan.exercise.name if plan.exercise else None,
                "week_start": plan.week_start.isoformat(),
                "sets": parse_sets_json(plan.sets_json),
                "advice": advice[:200] if advice else None,
            }
        )

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "window_days": days,
        "active_crew_id": user.active_crew_id,
        "user": {
            "id": user.id,
            "display_name": user.display_name,
            "short_code": user.short_code,
            "phase": user.phase.value if user.phase else None,
            "log_level": user.log_level.value if getattr(user, "log_level", None) else "minimal",
            "body_weight": user.body_weight,
            "height_cm": user.height_cm,
            "experience_months": effective_experience_months(user),
            "sex": getattr(user, "sex", None),
            "age": getattr(user, "age", None),
            "active_crew_id": user.active_crew_id,
        },
        "body_weight_series": [
            {"weight": row.weight, "recorded_at": _iso(row.recorded_at)} for row in bw
        ],
        "notes_timeline": [
            {
                "exercise_id": n.exercise_id,
                "exercise_name": n.exercise_name,
                "session_id": n.session_id,
                "text": n.text,
                "created_at": _iso(n.created_at),
            }
            for n in notes
        ],
        "exercise_state": [
            {
                "exercise_id": st.exercise_id,
                "exercise_name": st.exercise.name if st.exercise else None,
                "machine_name": (
                    (st.exercise.machine_name if st.exercise else None)
                    or (
                        arch_machines.get(name_key(st.exercise.name))
                        if st.exercise and st.exercise.name
                        else None
                    )
                ),
                "muscles": muscles_payload(
                    parse_muscle_groups(
                        (st.exercise.muscle_groups if st.exercise else None)
                        or (
                            arch_muscles.get(name_key(st.exercise.name))
                            if st.exercise and st.exercise.name
                            else None
                        )
                    )
                ),
                "superset_pair_key": (
                    (st.exercise.superset_pair_key if st.exercise else None)
                    or (
                        arch_pairs.get(name_key(st.exercise.name))
                        if st.exercise and st.exercise.name
                        else None
                    )
                ),
                "bodyweight": bool(st.exercise.bodyweight) if st.exercise and not getattr(st.exercise, "timed", False) else False,
                "timed": bool(getattr(st.exercise, "timed", False)) if st.exercise else False,
                "working_weight": st.working_weight,
                "suggested_weight": st.suggested_weight,
                "pinned_weight": st.pinned_weight,
                "last_reps": st.last_reps,
                "last_sets": st.last_sets,
                "last_difficulty": st.last_difficulty.value if st.last_difficulty else None,
                "hard_streak": st.hard_streak,
                # Sticky UserExerciseState.note deprecated; notes come from notes_timeline
                "current_note": None,
                "updated_at": _iso(st.updated_at),
            }
            for st in states
        ],
        "adherence": {
            # scheduled_days in window = gym template weekdays from count_from
            # (NOT "how many times athlete was supposed to train over a year")
            # count_from ≥ bot_epoch and ≥ user join — no invented pre-bot misses
            # today's still-open slot is not a miss (today_open / status not_logged_yet)
            "bot_epoch": _iso(epoch),
            "count_from": _iso(count_from),
            "scheduled_days": scheduled_days,
            "logged_on_schedule": logged_on_schedule,
            "finished_sessions": finished_n,
            "first_session": _iso(first_session_date) if first_session_date else None,
            "logging_span_days": logging_span_days,
            "sparse": sparse,
            "slots": coverage["slots"],
            "visits": coverage["visits"],
            "missed": coverage["missed"],
            "today_open": coverage["today_open"],
            # Fair scolding: since first logged workout only
            "since_logging": {
                "scheduled_days": since_log_sched,
                "logged_on_schedule": since_log_logged,
                "missed_on_schedule": max(0, since_log_sched - since_log_logged),
                "finished_sessions": finished_n,
                "slots": coverage_since["slots"],
                "visits": coverage_since["visits"],
                "missed": coverage_since["missed"],
                "today_open": coverage_since["today_open"],
            },
            "last_7d": {
                "scheduled_days": scheduled_7,
                "logged_on_schedule": logged_7,
                "missed_on_schedule": max(0, scheduled_7 - logged_7),
                "finished_sessions": finished_7,
                "slots": coverage_7["slots"],
                "visits": coverage_7["visits"],
                "missed": coverage_7["missed"],
                "today_open": coverage_7["today_open"],
            },
        },
        "plan_calibration": plan_calibration,
        "plan_adherence": plan_adherence,
        "week_plans": week_plans,
        "sessions": session_payloads,
    }
