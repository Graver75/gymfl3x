from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.db.models import TemplateExercise, UserExerciseState, WorkoutSession, WorkoutTemplate
from app import ui_copy as ui


@dataclass
class FreeExercise:
    id: int | None
    name: str
    target_sets: int = 3
    target_reps_min: int = 8
    target_reps_max: int = 12
    weight_step: float = 2.5
    machine_name: str | None = None
    bodyweight: bool = False
    timed: bool = False


def touch_action_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def remember_superset_exit(current: list | tuple | str | None, pair_key: str | None) -> list[str]:
    """Pair keys the athlete left for this workout. Does not touch the program."""
    from app.services.forearm_superset_migrate import norm_pair_key

    off: list[str] = []
    raw: list | tuple | str = current or []
    if isinstance(raw, str):
        raw = [raw]
    for item in raw:
        key = norm_pair_key(None if item is None else str(item))
        if key and key not in off:
            off.append(key)
    key = norm_pair_key(pair_key)
    if key and key not in off:
        off.append(key)
    return off


def superset_is_off(data: dict | None, pair_key: str | None) -> bool:
    from app.services.forearm_superset_migrate import norm_pair_key

    key = norm_pair_key(pair_key)
    if not key:
        return False
    raw = (data or {}).get("superset_off") or []
    if isinstance(raw, str):
        raw = [raw]
    return key in {norm_pair_key(None if item is None else str(item)) for item in raw}


def rest_line(data: dict) -> str:
    """Frozen rest before this set. Not a live clock, and not ``last_action_at``.

    ``last_action_at`` is bumped on every button, so a clock based on it
    always showed a couple of seconds. ``rest_before_sec`` is fixed when
    the set starts: previous set finished → this set started.
    """
    raw = data.get("rest_before_sec")
    if raw is None or raw == "":
        return ""
    try:
        elapsed = int(raw)
    except (TypeError, ValueError):
        return ""
    if elapsed < 1:
        return ""
    from app.services.progression import format_clock

    return f"\n{ui.ICO_REST} Отдых: {format_clock(elapsed)}"


async def weight_hints_for_user(session, user_id: int, exercises: list) -> dict[int, float]:
    hints: dict[int, float] = {}
    ids = [ex.id for ex in exercises if getattr(ex, "id", None) is not None]
    if not ids:
        return hints
    result = await session.execute(
        select(UserExerciseState).where(
            UserExerciseState.user_id == user_id,
            UserExerciseState.exercise_id.in_(ids),
        )
    )
    for st in result.scalars().all():
        w = st.suggested_weight if st.suggested_weight is not None else st.working_weight
        if w is not None:
            hints[st.exercise_id] = float(w)
    return hints


def next_exercise_id(exercises: list, done_ids: set[int]) -> int | None:
    for ex in exercises:
        if ex.id not in done_ids:
            return ex.id
    return None


def session_map_text(
    template_name: str,
    exercises: list,
    done_ids: set[int],
    *,
    session_results: dict[int, str] | None = None,  # noqa: ARG001 — buttons show sets
    level_strips: list[str] | None = None,
    replacements: dict[int, str] | None = None,  # noqa: ARG001 — buttons show names
) -> str:
    total = len(exercises)
    done = sum(1 for ex in exercises if ex.id in done_ids)
    lines = [
        f"{ui.ICO_MAP} {ui.b(template_name)}",
        f"Прогресс: {ui.b(f'{done}/{total}')}",
    ]
    if level_strips:
        lines.append("")
        lines.append("📡 <b>Уровни сегодня</b>")
        lines.extend(level_strips)
    return "\n".join(lines)


async def load_template_with_exercises(session, template_id: int) -> WorkoutTemplate | None:
    result = await session.execute(
        select(WorkoutTemplate)
        .where(WorkoutTemplate.id == template_id)
        .options(selectinload(WorkoutTemplate.exercises))
    )
    return result.scalar_one_or_none()


def free_from_archive(item) -> FreeExercise:
    return FreeExercise(
        id=None,
        name=item.name,
        target_sets=item.target_sets or 3,
        target_reps_min=item.target_reps_min or 8,
        target_reps_max=item.target_reps_max or 12,
        weight_step=item.weight_step or 2.5,
        machine_name=getattr(item, "machine_name", None),
        bodyweight=bool(getattr(item, "bodyweight", False)),
        timed=bool(getattr(item, "timed", False)),
    )


async def resolve_exercise(session, data: dict):
    """Resolve current exercise from FSM.

    Template row may be gone mid-workout (deleted/replaced) — fall back to
    ``free_exercise`` blob so weight/reps buttons do not crash on None.
    """
    exercise_id = data.get("exercise_id")
    if exercise_id:
        row = await session.get(TemplateExercise, exercise_id)
        if row is not None:
            return row
    free = data.get("free_exercise") or {}
    if free.get("name"):
        return FreeExercise(
            id=None,
            name=free["name"],
            target_sets=int(free.get("target_sets") or 3),
            target_reps_min=int(free.get("target_reps_min") or 8),
            target_reps_max=int(free.get("target_reps_max") or 12),
            weight_step=float(free.get("weight_step") or 2.5),
            machine_name=free.get("machine_name"),
            bodyweight=bool(free.get("bodyweight")),
            timed=bool(free.get("timed")),
        )
    # Last resort: name still in FSM from template card
    name = (data.get("exercise_name") or "").strip()
    if name:
        return FreeExercise(
            id=None,
            name=name,
            target_sets=int(data.get("target_sets") or 3),
            target_reps_min=int(data.get("target_reps_min") or 8),
            target_reps_max=int(data.get("target_reps_max") or 12),
            weight_step=float(data.get("weight_step") or 2.5),
            machine_name=data.get("machine_name"),
            bodyweight=bool(data.get("bodyweight")),
            timed=bool(data.get("timed")),
        )
    return None
