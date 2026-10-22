from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from zoneinfo import ZoneInfo

from app.config import get_settings
from app.db.models import (
    BodyWeightLog,
    ExerciseNoteLog,
    NnDialogMessage,
    User,
    UserExerciseState,
    UserExerciseWeekPlan,
    WorkoutSession,
)
from app.services.metrics_log import log_body_weight
from app.services.progression import phase_from_experience


def can_open_admin(user: User) -> bool:
    return bool(user.is_admin or getattr(user, "is_program_admin", False))


def _now_tz() -> datetime:
    settings = get_settings()
    try:
        return datetime.now(ZoneInfo(settings.timezone))
    except Exception:
        return datetime.now(timezone.utc)


def _as_aware(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def calendar_months_elapsed(since: datetime, *, now: datetime | None = None) -> int:
    """Full calendar months from since → now (never negative)."""
    end = _as_aware(now or _now_tz())
    start = _as_aware(since)
    months = (end.year - start.year) * 12 + (end.month - start.month)
    if end.day < start.day:
        months -= 1
    return max(0, months)


def effective_experience_months(user: User, *, now: datetime | None = None) -> int | None:
    """Stazh in months: stored base + months since experience_as_of (or created_at)."""
    if user.experience_months is None:
        return None
    base = int(user.experience_months)
    as_of = getattr(user, "experience_as_of", None) or user.created_at
    if as_of is None:
        return base
    return base + calendar_months_elapsed(as_of, now=now)


def set_experience_months(user: User, months: int, *, now: datetime | None = None) -> None:
    """Record current total stazh; growth continues from this moment."""
    user.experience_months = int(months)
    user.experience_as_of = now or _now_tz()


async def get_or_create_user(
    session: AsyncSession,
    telegram_id: int,
    full_name: str,
) -> User:
    result = await session.execute(select(User).where(User.telegram_id == telegram_id))
    user = result.scalar_one_or_none()
    settings = get_settings()
    is_admin = telegram_id in settings.admin_telegram_ids

    if user is None:
        user = User(
            telegram_id=telegram_id,
            display_name=full_name[:64],
            short_code=_default_code(full_name),
            is_admin=is_admin,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user

    changed = False
    if is_admin and not user.is_admin:
        user.is_admin = True
        changed = True
    if changed:
        await session.commit()
        await session.refresh(user)
    return user


def default_short_code(name: str) -> str:
    """First letter of the name for recap codes — not unique."""
    cleaned = "".join(ch for ch in name if ch.isalpha())
    return (cleaned[:1] or "?").upper()


def public_name(user: User | None, *, fallback: str = "?") -> str:
    """Human-facing label for digests / AI / group pings (prefer display name)."""
    if user is None:
        return fallback
    name = (getattr(user, "display_name", None) or "").strip()
    if name:
        return name[:64]
    code = (getattr(user, "short_code", None) or "").strip()
    return code[:32] or fallback


def _default_code(name: str) -> str:
    return default_short_code(name)


async def apply_onboarding(
    session: AsyncSession,
    user: User,
    *,
    display_name: str,
    short_code: str | None = None,
    body_weight: float,
    height_cm: float | None,
    experience_months: int,
    sex: str | None = None,
    age: int | None = None,
) -> User:
    user.display_name = (display_name or "Athlete")[:64]
    code = (short_code or default_short_code(user.display_name) or "?").strip().upper()
    user.short_code = code[:8] or "?"
    user.body_weight = float(body_weight)
    if height_cm is not None:
        try:
            user.height_cm = float(height_cm)
        except (TypeError, ValueError):
            user.height_cm = None
    else:
        user.height_cm = None
    if age is not None:
        try:
            user.age = int(age)
        except (TypeError, ValueError):
            pass
    if sex in {"male", "female"}:
        user.sex = sex
    set_experience_months(user, int(experience_months))
    user.phase = phase_from_experience(int(experience_months))
    user.onboarding_done = True
    await log_body_weight(session, user.id, float(body_weight))
    from app.services.crew import ensure_solo_crew, fix_active_crew

    await ensure_solo_crew(session, user)
    await fix_active_crew(session, user)
    await session.commit()
    await session.refresh(user)
    return user


async def reset_own_training_data(session: AsyncSession, user_id: int) -> dict[str, int]:
    """Wipe personal training/NN data. Keeps profile identity, roles, settings."""
    # Note logs first (FK to sessions)
    notes = await session.execute(
        delete(ExerciseNoteLog).where(ExerciseNoteLog.user_id == user_id)
    )
    # Sessions cascade to session_sets
    sessions = await session.execute(
        delete(WorkoutSession).where(WorkoutSession.user_id == user_id)
    )
    states = await session.execute(
        delete(UserExerciseState).where(UserExerciseState.user_id == user_id)
    )
    bw = await session.execute(
        delete(BodyWeightLog).where(BodyWeightLog.user_id == user_id)
    )
    dialog = await session.execute(
        delete(NnDialogMessage).where(NnDialogMessage.user_id == user_id)
    )
    plans = await session.execute(
        delete(UserExerciseWeekPlan).where(UserExerciseWeekPlan.user_id == user_id)
    )
    await session.commit()
    return {
        "sessions": sessions.rowcount or 0,
        "exercise_states": states.rowcount or 0,
        "body_weight_logs": bw.rowcount or 0,
        "note_logs": notes.rowcount or 0,
        "nn_dialog": dialog.rowcount or 0,
        "week_plans": plans.rowcount or 0,
    }
