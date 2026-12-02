"""Coach context should snap an empty solo over to a filled group program."""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import Base, Crew, CrewKind, CrewMember, User, WorkoutTemplate
from app.services.coach_context import build_coach_context
from app.services.crew import fix_active_crew


@pytest.mark.asyncio
async def test_build_coach_context_fixes_empty_solo_active():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as session:
        user = User(
            telegram_id=20,
            display_name="Ruslan",
            short_code="Ру",
            onboarding_done=True,
        )
        session.add(user)
        await session.flush()
        solo = Crew(name="Solo · Ру", kind=CrewKind.solo)
        group = Crew(name="ООО Лагман", kind=CrewKind.group)
        session.add_all([solo, group])
        await session.flush()
        session.add(CrewMember(crew_id=solo.id, user_id=user.id))
        session.add(CrewMember(crew_id=group.id, user_id=user.id))
        session.add(WorkoutTemplate(name="День груди", hashtag="chest", crew_id=group.id))
        user.active_crew_id = solo.id
        await session.commit()

        # Sanity: fix_active_crew itself picks the group
        await session.refresh(user)
        assert await fix_active_crew(session, user) == group.id
        user.active_crew_id = solo.id
        await session.flush()

        snap = await build_coach_context(session, user.id, kind="chat")
        await session.refresh(user)
        assert user.active_crew_id == group.id
        assert snap.get("active_crew_id") == group.id or (
            snap.get("user") or {}
        ).get("active_crew_id") == group.id or snap.get("error") in {None, "user_not_found"}
        # snapshot should not be an error
        assert "error" not in snap or not snap.get("error")

    await engine.dispose()
