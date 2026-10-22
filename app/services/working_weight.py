"""Pinned (calibrated) working weight per athlete × exercise.

Set by the athlete from the weight screen; auto-adjusted after a workout:
down on pain in the exercise note / repeated failure, up after two clean
sessions at the top of the rep range. AI plans and live tips are forced to it.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    ExerciseNoteLog,
    SessionSet,
    SessionStatus,
    TemplateExercise,
    UserExerciseState,
    WorkoutSession,
    WorkoutTemplate,
)

logger = logging.getLogger("gymflex.working_weight")

PAIN_RE = re.compile(
    r"бол[ьиея]|болит|больно|дискомфорт|травм|тянет|защем|хруст", re.IGNORECASE
)
EASY_MAX_RPE = 8


def pin_step(exercise: TemplateExercise) -> float:
    step = float(exercise.weight_step or 2.5)
    return step if 0 < step <= 5 else 2.5


def _round_to(kg: float, step: float) -> float:
    return round(round(kg / step) * step, 2)


def _norm(name: str | None) -> str:
    return re.sub(r"\s+", " ", (name or "").replace("ё", "е").lower()).strip()


async def _same_exercises(
    session: AsyncSession, exercise: TemplateExercise
) -> list[TemplateExercise]:
    """This exercise plus same-named ones in the same crew's other days."""
    tpl = await session.get(WorkoutTemplate, exercise.template_id)
    crew_id = tpl.crew_id if tpl else None
    rows = (
        await session.execute(
            select(TemplateExercise)
            .join(WorkoutTemplate, WorkoutTemplate.id == TemplateExercise.template_id)
            .where(WorkoutTemplate.crew_id == crew_id)
        )
    ).scalars().all()
    key = _norm(exercise.name)
    same = [ex for ex in rows if _norm(ex.name) == key and not ex.bodyweight]
    return same or [exercise]


async def _state(
    session: AsyncSession, user_id: int, exercise_id: int
) -> UserExerciseState:
    st = (
        await session.execute(
            select(UserExerciseState).where(
                UserExerciseState.user_id == user_id,
                UserExerciseState.exercise_id == exercise_id,
            )
        )
    ).scalar_one_or_none()
    if st is None:
        st = UserExerciseState(user_id=user_id, exercise_id=exercise_id)
        session.add(st)
    return st


async def set_pinned_weight(
    session: AsyncSession,
    *,
    user_id: int,
    exercise: TemplateExercise,
    kg: float | None,
    by: str = "user",
    reason: str | None = None,
) -> None:
    """Pin (or clear with kg=None) for this exercise and its same-named twins. No commit."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for ex in await _same_exercises(session, exercise):
        st = await _state(session, user_id, ex.id)
        st.pinned_weight = float(kg) if kg is not None else None
        st.pinned_at = now if kg is not None else None
        st.pinned_by = by if kg is not None else None
        st.pinned_reason = reason if kg is not None else None
        if kg is not None:
            st.suggested_weight = float(kg)


async def pinned_weights(
    session: AsyncSession, user_id: int, exercise_ids: list[int]
) -> dict[int, float]:
    if not exercise_ids:
        return {}
    rows = (
        await session.execute(
            select(UserExerciseState.exercise_id, UserExerciseState.pinned_weight).where(
                UserExerciseState.user_id == user_id,
                UserExerciseState.exercise_id.in_(exercise_ids),
                UserExerciseState.pinned_weight.is_not(None),
            )
        )
    ).all()
    return {int(eid): float(kg) for eid, kg in rows}


def _session_verdict(
    sets: list[SessionSet], exercise: TemplateExercise, pinned: float
) -> str | None:
    """'easy' | 'fail' | None for one session's sets of this exercise at the pinned weight."""
    mains = [s for s in sets if not (s.drop_index or 0)]
    if not mains:
        return None
    has_drop = any((s.drop_index or 0) > 0 for s in sets)
    at_pin = [s for s in mains if float(s.weight or 0) >= pinned - 0.01]
    lo = int(exercise.target_reps_min or 1)
    hi = int(exercise.target_reps_max or lo)
    if at_pin and (has_drop or any(int(s.reps or 0) < lo for s in at_pin)):
        return "fail"
    if (
        len(at_pin) == len(mains)
        and len(mains) >= int(exercise.target_sets or 1)
        and not has_drop
        and all(int(s.reps or 0) >= hi for s in mains)
        and all((s.rpe_1_10 or 0) <= EASY_MAX_RPE for s in mains)
    ):
        return "easy"
    return None


async def _previous_sets(
    session: AsyncSession,
    *,
    user_id: int,
    exercise_id: int,
    before: WorkoutSession,
    since: datetime | None,
) -> list[SessionSet]:
    """Sets of the previous finished session with this exercise, finished after ``since``."""
    conds = [
        WorkoutSession.user_id == user_id,
        WorkoutSession.status == SessionStatus.finished,
        WorkoutSession.id != before.id,
        WorkoutSession.session_date <= before.session_date,
        SessionSet.exercise_id == exercise_id,
    ]
    if since is not None:
        conds.append(WorkoutSession.finished_at >= since)
    prev = (
        await session.execute(
            select(WorkoutSession.id)
            .join(SessionSet, SessionSet.session_id == WorkoutSession.id)
            .where(*conds)
            .order_by(WorkoutSession.session_date.desc(), WorkoutSession.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if prev is None:
        return []
    return list(
        (
            await session.execute(
                select(SessionSet).where(
                    SessionSet.session_id == prev, SessionSet.exercise_id == exercise_id
                )
            )
        ).scalars().all()
    )


async def auto_adjust_after_session(
    session: AsyncSession, *, user_id: int, ws: WorkoutSession
) -> list[str]:
    """Adjust pinned weights from a just-finished session. Commits. Returns notices."""
    by_ex: dict[int, list[SessionSet]] = {}
    for s in ws.sets or []:
        if s.exercise_id:
            by_ex.setdefault(int(s.exercise_id), []).append(s)
    pins = await pinned_weights(session, user_id, list(by_ex))
    if not pins:
        return []

    notes = (
        await session.execute(
            select(ExerciseNoteLog).where(
                ExerciseNoteLog.user_id == user_id,
                ExerciseNoteLog.session_id == ws.id,
            )
        )
    ).scalars().all()
    pain_ex = {
        int(n.exercise_id)
        for n in notes
        if n.exercise_id and not n.cleared and PAIN_RE.search(n.text or "")
    }

    notices: list[str] = []
    done: set[str] = set()
    for ex_id, pinned in pins.items():
        exercise = await session.get(TemplateExercise, ex_id)
        if exercise is None or exercise.bodyweight or _norm(exercise.name) in done:
            continue
        step = pin_step(exercise)
        cur = _session_verdict(by_ex[ex_id], exercise, pinned)
        new: float | None = None
        reason = ""
        if ex_id in pain_ex:
            new = min(pinned - step, _round_to(pinned * 0.9, step))
            reason = "в заметке к упражнению боль/дискомфорт"
        elif cur == "fail" and (ws.pain_1_5 or 0) >= 4:
            new = pinned - step
            reason = "не добил повторы при отмеченной боли"
        elif cur in {"fail", "easy"}:
            st = await _state(session, user_id, ex_id)
            prev_sets = await _previous_sets(
                session, user_id=user_id, exercise_id=ex_id, before=ws, since=st.pinned_at
            )
            prev = _session_verdict(prev_sets, exercise, pinned) if prev_sets else None
            if cur == prev == "fail":
                new = pinned - step
                lo = exercise.target_reps_min
                reason = f"два раза подряд не добил {lo} повторов или дропался"
            elif cur == prev == "easy":
                new = pinned + step
                reason = (
                    f"два раза подряд {exercise.target_sets}×{exercise.target_reps_max}+ чисто"
                )
        if new is None or new <= 0 or abs(new - pinned) < 0.01:
            continue
        new = round(new, 2)
        await set_pinned_weight(
            session,
            user_id=user_id,
            exercise=exercise,
            kg=new,
            by="auto_up" if new > pinned else "auto_down",
            reason=reason,
        )
        done.add(_norm(exercise.name))
        arrow = "⬆️" if new > pinned else "⬇️"
        notices.append(
            f"🎯 {arrow} «{exercise.name}»: рабочий вес {pinned:g} → {new:g} кг — {reason}."
        )
        logger.info("pin auto user=%s ex=%s %s→%s (%s)", user_id, ex_id, pinned, new, reason)
    if notices:
        await session.commit()
    return notices
