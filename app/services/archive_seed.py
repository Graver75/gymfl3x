"""Seed / fill exercise_archive from archive_catalog (templates unchanged except by-name sync)."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.data.archive_catalog import iter_fixes, iter_new_catalog
from app.data.muscle_groups import serialize_muscle_groups
from app.db.models import ExerciseArchive
from app.services.archive import (
    name_key,
    set_machine_for_exercise_name,
    set_muscle_groups_for_exercise_name,
    upsert_archive,
)

logger = logging.getLogger("gymflex.archive_seed")


async def seed_archive_catalog(session: AsyncSession) -> dict[str, Any]:
    existing = {
        a.name_key: a
        for a in (await session.execute(select(ExerciseArchive))).scalars().all()
    }
    added = 0
    filled = 0
    fixed = 0
    skipped = 0

    for row in iter_fixes():
        name = row["name"]
        key = name_key(name)
        item = existing.get(key)
        if item is None:
            # Create as archive-only if somehow missing
            muscles_raw = serialize_muscle_groups(row.get("muscles"))
            await upsert_archive(
                session,
                name,
                machine_name=row.get("machine_name"),
                muscle_groups=muscles_raw,
                overwrite_machine=True,
                overwrite_muscle_groups=True,
            )
            added += 1
            existing[key] = (
                await session.execute(
                    select(ExerciseArchive).where(ExerciseArchive.name_key == key)
                )
            ).scalar_one()
            continue

        did = False
        if row.get("force_machine") or not item.machine_name:
            if row.get("machine_name"):
                await set_machine_for_exercise_name(
                    session, name, row["machine_name"]
                )
                did = True
        if row.get("force_muscles") or not item.muscle_groups:
            if row.get("muscles"):
                await set_muscle_groups_for_exercise_name(
                    session, name, list(row["muscles"])
                )
                did = True
        if did:
            fixed += 1

    for row in iter_new_catalog():
        name = row["name"]
        key = name_key(name)
        if key in existing:
            skipped += 1
            # Fill empty machine/muscles only
            item = existing[key]
            did = False
            if not item.machine_name and row.get("machine_name"):
                await set_machine_for_exercise_name(
                    session, name, row["machine_name"]
                )
                did = True
            if not item.muscle_groups and row.get("muscles"):
                await set_muscle_groups_for_exercise_name(
                    session, name, list(row["muscles"])
                )
                did = True
            if did:
                filled += 1
            continue

        muscles_raw = serialize_muscle_groups(row.get("muscles"))
        await upsert_archive(
            session,
            name,
            target_sets=int(row.get("target_sets") or 3),
            target_reps_min=int(row.get("target_reps_min") or 8),
            target_reps_max=int(row.get("target_reps_max") or 12),
            weight_step=float(row.get("weight_step") if row.get("weight_step") is not None else 2.5),
            machine_name=row.get("machine_name"),
            muscle_groups=muscles_raw,
            bodyweight=bool(row.get("bodyweight")),
            timed=bool(row.get("timed")),
            overwrite_targets=True,
            overwrite_machine=True,
            overwrite_muscle_groups=True,
            overwrite_bodyweight=True,
            overwrite_timed=bool(row.get("timed")),
        )
        added += 1
        existing[key] = True  # type: ignore[assignment]

    await session.commit()
    result = {
        "added": added,
        "fixed": fixed,
        "filled": filled,
        "skipped": skipped,
        "archive_total": len(
            (await session.execute(select(ExerciseArchive))).scalars().all()
        ),
    }
    logger.info("archive_seed %s", result)
    return result
