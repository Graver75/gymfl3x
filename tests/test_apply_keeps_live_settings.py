"""Applying a stale draft must not revert exercise settings it didn't edit."""

from __future__ import annotations

import copy

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import Base, Crew, CrewKind, TemplateExercise, WorkoutTemplate
from app.services.program_proposal import apply_draft_dict, snapshot_live


async def _setup(factory):
    async with factory() as session:
        crew = Crew(name="Crew", kind=CrewKind.group)
        session.add(crew)
        await session.flush()
        tpl = WorkoutTemplate(name="День груди", hashtag="chest", crew_id=crew.id)
        session.add(tpl)
        await session.flush()
        a = TemplateExercise(
            template_id=tpl.id, name="Бабочка", position=0, bodyweight=True,
            target_sets=3, target_reps_min=12, target_reps_max=15, weight_step=2.5,
        )
        b = TemplateExercise(
            template_id=tpl.id, name="Обабочка", position=1,
            target_sets=3, target_reps_min=12, target_reps_max=15, weight_step=2.5,
        )
        session.add_all([a, b])
        await session.commit()
        return crew.id, tpl.id, a.id, b.id


@pytest.mark.asyncio
async def test_reorder_keeps_settings_changed_after_snapshot():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    crew_id, tpl_id, a_id, b_id = await _setup(factory)

    async with factory() as session:
        base = await snapshot_live(session, crew_id)
        draft = copy.deepcopy(base)
        exs = draft["templates"][0]["exercises"]
        exs.reverse()

        a = await session.get(TemplateExercise, a_id)
        a.bodyweight = False
        b = await session.get(TemplateExercise, b_id)
        b.superset_pair_key = "fly"
        await session.commit()

        await apply_draft_dict(
            session, crew_id, draft, None, detail="t",
            upsert_custom_archive=False, base=base,
        )
        await session.commit()

        rows = {
            e.id: e
            for e in (
                await session.execute(
                    select(TemplateExercise).where(TemplateExercise.template_id == tpl_id)
                )
            ).scalars()
        }
        assert rows[a_id].bodyweight is False
        assert rows[b_id].superset_pair_key == "fly"
        assert rows[b_id].position == 0 and rows[a_id].position == 1
    await engine.dispose()


@pytest.mark.asyncio
async def test_explicit_draft_edit_still_applies():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    crew_id, tpl_id, a_id, b_id = await _setup(factory)

    async with factory() as session:
        base = await snapshot_live(session, crew_id)
        draft = copy.deepcopy(base)
        for ex in draft["templates"][0]["exercises"]:
            ex["superset_pair_key"] = "fly"
            if ex["name"] == "Бабочка":
                ex["bodyweight"] = False
                ex["target_sets"] = 4

        await apply_draft_dict(
            session, crew_id, draft, None, detail="t",
            upsert_custom_archive=False, base=base,
        )
        await session.commit()

        a = await session.get(TemplateExercise, a_id)
        b = await session.get(TemplateExercise, b_id)
        assert a.bodyweight is False and a.target_sets == 4
        assert a.superset_pair_key == "fly" and b.superset_pair_key == "fly"
    await engine.dispose()
