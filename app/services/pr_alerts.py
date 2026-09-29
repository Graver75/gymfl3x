"""Detect personal records and format PR alert lines."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app import ui_copy as ui
from app.db.models import SessionSet, SessionStatus, WorkoutSession
from app.services.archive import name_key


async def detect_session_prs(
    session: AsyncSession,
    *,
    user_id: int,
    current: WorkoutSession,
) -> list[str]:
    """Return human lines for new weight PRs in this finished session vs history."""
    if not current.sets:
        result = await session.execute(
            select(WorkoutSession)
            .where(WorkoutSession.id == current.id)
            .options(selectinload(WorkoutSession.sets))
        )
        current = result.scalar_one()

    # Best weight before this session, by exercise name key
    hist = (
        await session.execute(
            select(SessionSet)
            .join(WorkoutSession, SessionSet.session_id == WorkoutSession.id)
            .where(
                WorkoutSession.user_id == user_id,
                WorkoutSession.status == SessionStatus.finished,
                WorkoutSession.id != current.id,
            )
        )
    ).scalars().all()

    best_before: dict[str, float] = {}
    for s in hist:
        key = name_key(s.exercise_name)
        w = float(s.weight or 0)
        if w <= 0:
            continue
        if key not in best_before or w > best_before[key]:
            best_before[key] = w

    best_now: dict[str, tuple[str, float]] = {}
    for s in current.sets or []:
        key = name_key(s.exercise_name)
        w = float(s.weight or 0)
        if w <= 0:
            continue
        prev = best_now.get(key)
        if prev is None or w > prev[1]:
            best_now[key] = (s.exercise_name, w)

    lines: list[str] = []
    for key, (name, w) in sorted(best_now.items(), key=lambda kv: kv[1][0].lower()):
        before = best_before.get(key)
        if before is None or w > before + 1e-6:
            if before is None:
                lines.append(f"{ui.ICO_PR} PR · {ui.esc(name)}: {w:g} кг (первый)")
            else:
                lines.append(
                    f"{ui.ICO_PR} PR · {ui.esc(name)}: {w:g} кг "
                    f"(было {before:g})"
                )
    return lines


def format_pr_block(lines: list[str]) -> str:
    if not lines:
        return ""
    return "\n".join(lines)
