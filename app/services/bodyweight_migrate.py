"""Seed bodyweight flags for known no-load exercises."""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AppSetting, ExerciseArchive, TemplateExercise
from app.services.archive import name_key, upsert_archive

logger = logging.getLogger(__name__)

BODYWEIGHT_NAME_KEYS = frozenset({"подъём ног к корпусу"})
BODYWEIGHT_SEED_FLAG = "bodyweight_flags_v1"


async def seed_bodyweight_flags(session: AsyncSession) -> int:
    """Set bodyweight=True for known name_keys on TE + archive. Returns rows touched."""
    row = await session.get(AppSetting, BODYWEIGHT_SEED_FLAG)
    if row is not None:
        return 0

    touched = 0
    for ex in (await session.execute(select(TemplateExercise))).scalars().all():
        if name_key(ex.name) in BODYWEIGHT_NAME_KEYS and not ex.bodyweight:
            ex.bodyweight = True
            touched += 1
    for arch in (await session.execute(select(ExerciseArchive))).scalars().all():
        if arch.name_key in BODYWEIGHT_NAME_KEYS and not arch.bodyweight:
            arch.bodyweight = True
            touched += 1

    # Ensure archive rows for known names get the flag even if TE was already true
    for ex in (await session.execute(select(TemplateExercise))).scalars().all():
        if name_key(ex.name) in BODYWEIGHT_NAME_KEYS:
            await upsert_archive(
                session,
                ex.name,
                bodyweight=True,
                overwrite_bodyweight=True,
            )

    session.add(AppSetting(key=BODYWEIGHT_SEED_FLAG, value="1"))
    await session.commit()
    logger.info("Bodyweight flag seed: touched≈%s rows", touched)
    return touched
