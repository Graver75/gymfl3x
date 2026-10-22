"""apply_draft_dict on sqlite."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload

from app.db.models import (
    Base,
    Crew,
    CrewKind,
    CrewMember,
    TemplateExercise,
    User,
    UserExerciseState,
    WorkoutTemplate,
)
from app.services.program_proposal import (
    add_exercise,
    add_template,
    apply_draft_dict,
    empty_schedule,
    set_day,
    snapshot_live,
)


@pytest.mark.asyncio
async def test_apply_new_program():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as session:
        user = User(
            telegram_id=1,
            display_name="Test",
            short_code="T",
            onboarding_done=True,
        )
        session.add(user)
        await session.flush()
        crew = Crew(name="Solo Test", kind=CrewKind.solo)
        session.add(crew)
        await session.flush()
        session.add(CrewMember(crew_id=crew.id, user_id=user.id))
        await session.flush()

        draft = {"templates": [], "schedule": empty_schedule()}
        add_template(draft, "Грудь")
        add_exercise(draft, 0, "Жим", 3, 8, 10, 2.5)
        set_day(draft, 0, 0)

        await apply_draft_dict(
            session, crew.id, draft, user.id, detail="test", upsert_custom_archive=False
        )
        await session.commit()

        live = await snapshot_live(session, crew.id)
        assert len(live["templates"]) == 1
        assert live["templates"][0]["name"] == "Грудь"
        assert live["templates"][0]["exercises"][0]["name"] == "Жим"
        assert live["schedule"]["0"] is not None

        tpls = (
            await session.execute(
                select(WorkoutTemplate).where(WorkoutTemplate.crew_id == crew.id)
            )
        ).scalars().all()
        assert len(tpls) == 1

    await engine.dispose()


@pytest.mark.asyncio
async def test_apply_removes_exercise_with_user_state():
    """SQLite ORM must not SET NULL user_exercise_state.exercise_id on delete."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as session:
        user = User(
            telegram_id=2,
            display_name="Athlete",
            short_code="A",
            onboarding_done=True,
        )
        session.add(user)
        await session.flush()
        crew = Crew(name="Crew", kind=CrewKind.group)
        session.add(crew)
        await session.flush()
        session.add(CrewMember(crew_id=crew.id, user_id=user.id))
        tpl = WorkoutTemplate(name="День A", hashtag="a", crew_id=crew.id)
        session.add(tpl)
        await session.flush()
        keep = TemplateExercise(
            template_id=tpl.id,
            name="Жим",
            position=0,
            target_sets=3,
            target_reps_min=8,
            target_reps_max=10,
            weight_step=2.5,
        )
        drop = TemplateExercise(
            template_id=tpl.id,
            name="Разводка",
            position=1,
            target_sets=3,
            target_reps_min=10,
            target_reps_max=12,
            weight_step=2.5,
        )
        session.add_all([keep, drop])
        await session.flush()
        session.add(
            UserExerciseState(
                user_id=user.id, exercise_id=drop.id, working_weight=20.0
            )
        )
        await session.commit()

        live = await snapshot_live(session, crew.id)
        live["templates"][0]["exercises"] = [
            e for e in live["templates"][0]["exercises"] if e["name"] == "Жим"
        ]
        await apply_draft_dict(
            session, crew.id, live, user.id, detail="drop", upsert_custom_archive=False
        )
        await session.commit()

        left = (
            await session.execute(
                select(TemplateExercise).where(TemplateExercise.template_id == tpl.id)
            )
        ).scalars().all()
        assert [e.name for e in left] == ["Жим"]
        states = (
            await session.execute(
                select(UserExerciseState).where(UserExerciseState.user_id == user.id)
            )
        ).scalars().all()
        assert states == []

    await engine.dispose()
