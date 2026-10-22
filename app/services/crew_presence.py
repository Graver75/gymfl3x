"""Who from the crew is in which exercise of the same template right now."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone

from aiogram.fsm.storage.base import BaseStorage, StorageKey
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import SessionStatus, User, WorkoutSession, WorkoutTemplate
from app.services.crew import crew_member_user_ids
from app.states import WorkoutSG

# States where the user has an exercise card open (not the map / menus).
_IN_EXERCISE = {
    s.state
    for s in (
        WorkoutSG.weight,
        WorkoutSG.custom_weight,
        WorkoutSG.reps,
        WorkoutSG.custom_reps,
        WorkoutSG.set_rpe,
        WorkoutSG.after_set,
        WorkoutSG.note,
    )
}
_STALE = timedelta(minutes=40)


def _is_stale(raw: object) -> bool:
    if not raw:
        return True
    try:
        at = datetime.fromisoformat(str(raw))
    except ValueError:
        return True
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - at > _STALE


async def crew_positions(
    session: AsyncSession,
    storage: BaseStorage,
    bot_id: int,
    *,
    viewer_user_id: int,
    template: WorkoutTemplate,
) -> dict[int, list[str]]:
    """template exercise_id → short codes of crew mates currently in it."""
    if template.crew_id is None:
        return {}
    mates = await crew_member_user_ids(session, template.crew_id)
    mates.discard(viewer_user_id)
    if not mates:
        return {}
    rows = (
        await session.execute(
            select(WorkoutSession.id, User.telegram_id, User.short_code)
            .join(User, User.id == WorkoutSession.user_id)
            .where(
                WorkoutSession.user_id.in_(mates),
                WorkoutSession.template_id == template.id,
                WorkoutSession.status == SessionStatus.active,
            )
        )
    ).all()
    ex_ids = {int(e.id) for e in template.exercises}
    out: dict[int, list[str]] = defaultdict(list)
    for sid, tg_id, code in rows:
        key = StorageKey(bot_id=bot_id, chat_id=int(tg_id), user_id=int(tg_id))
        if await storage.get_state(key) not in _IN_EXERCISE:
            continue
        data = await storage.get_data(key)
        if data.get("session_id") != sid or _is_stale(data.get("last_action_at")):
            continue
        ex = data.get("replace_slot_id") or data.get("exercise_id")
        try:
            ex = int(ex)
        except (TypeError, ValueError):
            continue
        if ex in ex_ids and code:
            out[ex].append(str(code))
    return {k: sorted(v) for k, v in out.items()}
