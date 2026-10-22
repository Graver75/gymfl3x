"""One-shot: merge «Hammer Strength плечи» → «Хаммер плечи» (history + templates)."""

from __future__ import annotations

import logging

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    AppSetting,
    ExerciseArchive,
    ExerciseNoteLog,
    SessionSet,
    TemplateExercise,
)
from app.services.archive import name_key, upsert_archive

logger = logging.getLogger("gymflex.hammer_shoulder")

SETTING_FLAG = "hammer_shoulder_merge_v1"

CANONICAL_NAME = "Хаммер плечи"
# Machine already used on both slots — keep as-is when present
DEFAULT_MACHINE = (
    "Hammer Strength Iso-Lateral Shoulder Press · вес на одну руку · старт 4.5 кг"
)

# Old name_keys that should fold into canonical
_OLD_KEYS = frozenset(
    {
        name_key("Hammer Strength плечи"),
        name_key("Hammer Strength  плечи"),  # double space variant
        name_key("hammer strength плечи"),
    }
)


def _is_old_name(name: str | None) -> bool:
    if not name:
        return False
    key = name_key(name)
    if key in _OLD_KEYS:
        return True
    # Extra safety: latin "hammer strength" + "плеч"
    low = key
    return "hammer strength" in low and "плеч" in low


async def migrate_hammer_shoulder_merge(session: AsyncSession) -> dict[str, int]:
    """Rename old Hammer Strength shoulder slots to «Хаммер плечи». Idempotent."""
    flag = await session.get(AppSetting, SETTING_FLAG)
    if flag and (flag.value or "").strip() == "1":
        return {"skipped": 1}

    counts = {
        "templates": 0,
        "sets": 0,
        "notes": 0,
        "archive_deleted": 0,
        "archive_upserted": 0,
    }

    # Prefer machine already on canonical or old rows
    machine = DEFAULT_MACHINE
    for name in (CANONICAL_NAME, "Hammer Strength плечи", "Hammer Strength  плечи"):
        row = (
            await session.execute(
                select(ExerciseArchive).where(
                    ExerciseArchive.name_key == name_key(name),
                    ExerciseArchive.owner_user_id.is_(None),
                )
            )
        ).scalar_one_or_none()
        if row and row.machine_name:
            machine = row.machine_name
            break

    # Template exercises
    templates = (await session.execute(select(TemplateExercise))).scalars().all()
    for ex in templates:
        if not _is_old_name(ex.name):
            # Also normalize canonical machine if missing
            if name_key(ex.name) == name_key(CANONICAL_NAME):
                if not ex.machine_name:
                    ex.machine_name = machine
                    counts["templates"] += 1
            continue
        ex.name = CANONICAL_NAME
        if not ex.machine_name:
            ex.machine_name = machine
        else:
            # Keep existing detailed machine; only fill if blank
            pass
        counts["templates"] += 1

    # Session sets — history merge by exercise_name
    sets = (
        await session.execute(
            select(SessionSet).where(SessionSet.exercise_name.is_not(None))
        )
    ).scalars().all()
    for row in sets:
        if _is_old_name(row.exercise_name):
            row.exercise_name = CANONICAL_NAME
            counts["sets"] += 1

    # Notes
    notes = (
        await session.execute(
            select(ExerciseNoteLog).where(ExerciseNoteLog.exercise_name.is_not(None))
        )
    ).scalars().all()
    for row in notes:
        if _is_old_name(row.exercise_name):
            row.exercise_name = CANONICAL_NAME
            counts["notes"] += 1

    # Archive: upsert canonical shared, delete old shared/personal duplicates
    await upsert_archive(
        session,
        CANONICAL_NAME,
        owner_user_id=None,
        machine_name=machine,
        overwrite_machine=True,
    )
    counts["archive_upserted"] = 1

    old_archives = (
        await session.execute(select(ExerciseArchive))
    ).scalars().all()
    for item in old_archives:
        if item.name_key == name_key(CANONICAL_NAME):
            if not item.machine_name:
                item.machine_name = machine
            continue
        if _is_old_name(item.name):
            await session.delete(item)
            counts["archive_deleted"] += 1

    if flag is None:
        session.add(AppSetting(key=SETTING_FLAG, value="1"))
    else:
        flag.value = "1"
    await session.commit()
    logger.info("Hammer shoulder merge: %s", counts)
    return counts
