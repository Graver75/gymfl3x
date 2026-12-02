"""Create a weekday program day from a free / build-day workout session."""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    ExerciseArchive,
    ScheduleDay,
    SessionSet,
    User,
    WorkoutSession,
    WorkoutTemplate,
)
from app.services.archive import add_exercise_to_template, name_key
from app.services.program_changelog import log_program_change
from app.services.reminders import WEEKDAY_NAMES


@dataclass
class BuildDayResult:
    template: WorkoutTemplate | None
    scheduled: bool
    skipped_schedule: bool
    exercise_count: int

    @property
    def day_title(self) -> str:
        if self.template is None:
            return ""
        return self.template.name

    @property
    def hashtag(self) -> str:
        if self.template is None:
            return ""
        return self.template.hashtag


def weekday_title(weekday: int) -> str:
    raw = WEEKDAY_NAMES[weekday] if 0 <= weekday <= 6 else "день"
    return raw[:1].upper() + raw[1:]


def weekday_hashtag(weekday: int) -> str:
    raw = WEEKDAY_NAMES[weekday] if 0 <= weekday <= 6 else "день"
    return raw.lower()[:64]


async def _archive_by_name(
    session: AsyncSession, name: str, *, user_id: int
) -> ExerciseArchive | None:
    key = name_key(name)
    rows = (
        await session.execute(
            select(ExerciseArchive).where(
                (ExerciseArchive.owner_user_id.is_(None))
                | (ExerciseArchive.owner_user_id == user_id)
            )
        )
    ).scalars().all()
    for row in rows:
        if name_key(row.name) == key:
            return row
    return None


def _ordered_exercise_names(sets: list[SessionSet]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for s in sets:
        name = (s.exercise_name or "").strip()
        if not name:
            continue
        key = name_key(name)
        if key in seen:
            continue
        seen.add(key)
        out.append(name)
    return out


async def create_day_template_from_session(
    session: AsyncSession,
    *,
    user: User,
    ws: WorkoutSession,
    weekday: int,
) -> BuildDayResult:
    """Persist exercises from a build-day session as a crew template.

    Binds ScheduleDay only when that weekday is free for the crew.
    """
    sets = list(ws.sets or [])
    names = _ordered_exercise_names(sets)
    if not names:
        return BuildDayResult(
            template=None, scheduled=False, skipped_schedule=False, exercise_count=0
        )
    if not user.active_crew_id:
        return BuildDayResult(
            template=None, scheduled=False, skipped_schedule=False, exercise_count=0
        )

    title = weekday_title(weekday)
    tag = weekday_hashtag(weekday)
    tpl = WorkoutTemplate(
        name=title,
        hashtag=tag,
        crew_id=user.active_crew_id,
    )
    session.add(tpl)
    await session.flush()

    id_by_key: dict[str, int] = {}
    for name in names:
        arch = await _archive_by_name(session, name, user_id=user.id)
        item, status = await add_exercise_to_template(
            session,
            tpl.id,
            name=name,
            target_sets=int(arch.target_sets) if arch else 3,
            target_reps_min=int(arch.target_reps_min) if arch else 8,
            target_reps_max=int(arch.target_reps_max) if arch else 12,
            weight_step=float(arch.weight_step) if arch else 2.5,
            machine_name=getattr(arch, "machine_name", None) if arch else None,
            muscle_groups=getattr(arch, "muscle_groups", None) if arch else None,
            superset_pair_key=getattr(arch, "superset_pair_key", None) if arch else None,
            bodyweight=bool(getattr(arch, "bodyweight", False)) if arch else None,
            timed=bool(getattr(arch, "timed", False)) if arch else None,
            archive_owner_id=None,
        )
        if item is not None:
            id_by_key[name_key(name)] = item.id
        elif status == "Это упражнение уже есть в шаблоне":
            # race / dup — fetch existing
            from app.db.models import TemplateExercise

            existing = (
                await session.execute(
                    select(TemplateExercise).where(
                        TemplateExercise.template_id == tpl.id
                    )
                )
            ).scalars().all()
            for ex in existing:
                if name_key(ex.name) == name_key(name):
                    id_by_key[name_key(name)] = ex.id
                    break

    for s in sets:
        key = name_key(s.exercise_name or "")
        te_id = id_by_key.get(key)
        if te_id is not None:
            s.exercise_id = te_id

    ws.template_id = tpl.id

    await log_program_change(
        session,
        action="tpl.create",
        actor_user_id=user.id,
        template_name=tpl.name,
        template_id=tpl.id,
        detail=f"#{tag} from session #{ws.id}",
        crew_id=user.active_crew_id,
        weekday=weekday,
    )

    scheduled = False
    skipped_schedule = False
    existing_day = (
        await session.execute(
            select(ScheduleDay).where(
                ScheduleDay.crew_id == user.active_crew_id,
                ScheduleDay.weekday == weekday,
            )
        )
    ).scalar_one_or_none()
    if existing_day is None:
        session.add(
            ScheduleDay(
                weekday=weekday,
                template_id=tpl.id,
                crew_id=user.active_crew_id,
            )
        )
        await log_program_change(
            session,
            action="sched.set",
            actor_user_id=user.id,
            template_name=tpl.name,
            template_id=tpl.id,
            crew_id=user.active_crew_id,
            weekday=weekday,
            detail=f"#{tag}",
        )
        scheduled = True
    else:
        skipped_schedule = True

    await session.flush()
    await session.refresh(tpl)
    return BuildDayResult(
        template=tpl,
        scheduled=scheduled,
        skipped_schedule=skipped_schedule,
        exercise_count=len(names),
    )


def format_build_day_notice(result: BuildDayResult) -> str | None:
    if result.template is None or result.exercise_count <= 0:
        return None
    lines = [
        f"Сохранили день <b>{result.day_title}</b> "
        f"(#{result.hashtag}) из этой тренировки "
        f"— {result.exercise_count} упр.",
    ]
    if result.scheduled:
        lines.append("Поставили его в график на этот день недели.")
    elif result.skipped_schedule:
        lines.append(
            "В графике на этот день уже другой день — "
            "подставь новый в программе."
        )
    lines.append("Название, состав и хэштег можно поменять в программе.")
    return "\n".join(lines)
