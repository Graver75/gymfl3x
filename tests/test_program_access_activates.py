"""Granting group program access makes that program active."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import Base, Crew, CrewKind, CrewMember, User, WorkoutTemplate
from app.services.crew import set_program_access


async def _session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, factory


@pytest.mark.asyncio
async def test_grant_access_switches_active_program():
    engine, factory = await _session()
    async with factory() as session:
        athlete = User(
            telegram_id=2, display_name="Ruslan", short_code="Ру", onboarding_done=True
        )
        session.add(athlete)
        await session.flush()
        solo = Crew(name="Solo", kind=CrewKind.solo)
        group = Crew(name="Лагман", kind=CrewKind.group)
        session.add_all([solo, group])
        await session.flush()
        session.add(CrewMember(crew_id=solo.id, user_id=athlete.id))
        session.add(WorkoutTemplate(name="День груди", hashtag="chest", crew_id=group.id))
        athlete.active_crew_id = solo.id
        await session.flush()

        changed = await set_program_access(session, athlete, group.id, True)
        await session.commit()
        await session.refresh(athlete)
        assert changed is True
        assert athlete.active_crew_id == group.id

    await engine.dispose()


@pytest.mark.asyncio
async def test_grant_can_skip_activating():
    engine, factory = await _session()
    async with factory() as session:
        athlete = User(
            telegram_id=3, display_name="Ivan", short_code="Ив", onboarding_done=True
        )
        session.add(athlete)
        await session.flush()
        solo = Crew(name="Solo", kind=CrewKind.solo)
        group = Crew(name="Лагман", kind=CrewKind.group)
        session.add_all([solo, group])
        await session.flush()
        session.add(CrewMember(crew_id=solo.id, user_id=athlete.id))
        athlete.active_crew_id = solo.id
        await session.flush()

        await set_program_access(
            session, athlete, group.id, True, make_active=False
        )
        await session.commit()
        await session.refresh(athlete)
        assert athlete.active_crew_id == solo.id

    await engine.dispose()
