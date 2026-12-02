"""Move plank holds off the bodyweight (reps) track onto duration in seconds.

Old logging asked «сколько повторений?» and stored that integer in ``reps``
with ``weight=0``. Catalog targets for plank are 30–60 (side plank 20–45),
i.e. the number the athlete typed is the hold in seconds.

If a plank set has a non-zero external weight, the number is ambiguous:
reps and weight are left as stored and ``duration_sec`` stays empty, so
history still shows the original weight×reps.

Idempotent: AppSetting flag ``timed_plank_v1`` plus per-row ``duration_sec``.
Runs on bot startup and via ``scripts/migrate_timed_plank.py``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AppSetting, ExerciseArchive, SessionSet, TemplateExercise
from app.services.archive import name_key, upsert_archive

logger = logging.getLogger(__name__)

TIMED_EXERCISE_NAMES = ("Планка", "Боковая планка")
TIMED_MIGRATE_FLAG = "timed_plank_v1"
# Bodyweight logs store 0; ignore float dust.
_ZERO_WEIGHT = 0.05


def timed_name_keys() -> frozenset[str]:
    return frozenset(name_key(n) for n in TIMED_EXERCISE_NAMES)


def is_timed_name(name: str | None) -> bool:
    if not name:
        return False
    return name_key(name) in timed_name_keys()


@dataclass
class TimedMigrationStats:
    skipped: bool = False
    exercises: int = 0
    archive: int = 0
    sets_converted: int = 0
    sets_kept: int = 0
    kept_ids: list[int] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "skipped": self.skipped,
            "exercises": self.exercises,
            "archive": self.archive,
            "sets_converted": self.sets_converted,
            "sets_kept": self.sets_kept,
            "kept_ids": list(self.kept_ids),
        }


def convert_timed_set_values(
    *,
    weight: float,
    reps: int,
    duration_sec: int | None,
) -> tuple[int | None, int, float, str]:
    """Return (duration_sec, reps, weight, action).

    action is ``skip`` (already timed), ``convert`` (reps were the hold),
    or ``keep`` (ambiguous — caller must not overwrite the row).
    """
    if duration_sec is not None and int(duration_sec) > 0:
        return int(duration_sec), int(reps or 0), float(weight or 0), "skip"
    w = float(weight or 0)
    r = int(reps or 0)
    if w <= _ZERO_WEIGHT and r > 0:
        return r, 0, 0.0, "convert"
    return None, r, w, "keep"


async def migrate_timed_planks(session: AsyncSession) -> TimedMigrationStats:
    """Flip plank exercises to timed and convert unambiguous old sets."""
    stats = TimedMigrationStats()
    flag = await session.get(AppSetting, TIMED_MIGRATE_FLAG)
    if flag is not None:
        stats.skipped = True
        return stats

    keys = timed_name_keys()
    for ex in (await session.execute(select(TemplateExercise))).scalars().all():
        if name_key(ex.name) not in keys:
            continue
        changed = False
        if not ex.timed:
            ex.timed = True
            changed = True
        if ex.bodyweight:
            ex.bodyweight = False
            changed = True
        if changed:
            stats.exercises += 1

    for arch in (await session.execute(select(ExerciseArchive))).scalars().all():
        if arch.name_key not in keys:
            continue
        changed = False
        if not arch.timed:
            arch.timed = True
            changed = True
        if arch.bodyweight:
            arch.bodyweight = False
            changed = True
        if changed:
            stats.archive += 1

    for canonical in TIMED_EXERCISE_NAMES:
        await upsert_archive(
            session,
            canonical,
            bodyweight=False,
            overwrite_bodyweight=True,
            timed=True,
            overwrite_timed=True,
        )

    sets = (await session.execute(select(SessionSet))).scalars().all()
    for row in sets:
        if not is_timed_name(row.exercise_name):
            continue
        dur, reps, weight, action = convert_timed_set_values(
            weight=float(row.weight or 0),
            reps=int(row.reps or 0),
            duration_sec=row.duration_sec,
        )
        if action == "convert":
            row.duration_sec = dur
            row.reps = reps
            row.weight = weight
            row.volume = 0.0
            stats.sets_converted += 1
        elif action == "keep":
            stats.sets_kept += 1
            if row.id is not None:
                stats.kept_ids.append(int(row.id))

    session.add(AppSetting(key=TIMED_MIGRATE_FLAG, value="1"))
    await session.commit()
    logger.info(
        "Timed plank migration: exercises=%s archive=%s sets=%s kept=%s",
        stats.exercises,
        stats.archive,
        stats.sets_converted,
        stats.sets_kept,
    )
    return stats
