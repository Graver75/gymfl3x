"""Admin op draft rich preview + program access apply."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import Base, Crew, CrewKind, CrewMember, User, WorkoutTemplate
from app.services.agent.admin_ops import (
    MUTATING_ACTIONS,
    apply_draft,
    format_op_draft_html,
    stage_op,
)
from app.services.agent.admin_tools import ADMIN_TOOL_NAMES


@pytest.mark.asyncio
async def test_program_access_grant_and_active_preview():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as session:
        admin = User(
            telegram_id=1, display_name="Admin", short_code="Ad", onboarding_done=True,
            is_admin=True,
        )
        athlete = User(
            telegram_id=2, display_name="Илья", short_code="Ил", onboarding_done=True,
        )
        session.add_all([admin, athlete])
        await session.flush()
        solo = Crew(name="Solo · Ил", kind=CrewKind.solo)
        group = Crew(name="ООО Лагман", kind=CrewKind.group)
        session.add_all([solo, group])
        await session.flush()
        session.add(CrewMember(crew_id=solo.id, user_id=athlete.id))
        session.add(WorkoutTemplate(name="День A", hashtag="a", crew_id=group.id))
        athlete.active_crew_id = solo.id
        await session.flush()

        assert "program_access" in MUTATING_ACTIONS
        assert "set_active_program" in MUTATING_ACTIONS
        assert "admin_set_program_access" in ADMIN_TOOL_NAMES
        assert "admin_set_active_program" in ADMIN_TOOL_NAMES

        draft = await stage_op(
            session,
            admin_user_id=admin.id,
            action="program_access",
            args={
                "user_id": athlete.id,
                "crew_id": group.id,
                "enabled": True,
                "make_active": True,
            },
            summary="grant",
        )
        html = await format_op_draft_html(session, draft)
        assert "Было" in html and "Станет" in html
        assert "Лагман" in html
        assert "нет доступа" in html
        assert "активная" in html.lower() or "★" in html

        result = await apply_draft(session, draft)
        assert result.get("ok")
        await session.commit()
        await session.refresh(athlete)
        assert athlete.active_crew_id == group.id

    await engine.dispose()


@pytest.mark.asyncio
async def test_program_edit_preview_has_diff():
    from app.services.agent.admin_program_edit import apply_ops
    from app.services.program_proposal import snapshot_live
    from app.db.models import TemplateExercise

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as session:
        admin = User(
            telegram_id=9, display_name="Admin", short_code="A", onboarding_done=True,
            is_admin=True,
        )
        session.add(admin)
        await session.flush()
        crew = Crew(name="Crew", kind=CrewKind.group)
        session.add(crew)
        await session.flush()
        tpl = WorkoutTemplate(name="Спина", hashtag="s", crew_id=crew.id)
        session.add(tpl)
        await session.flush()
        for i, name in enumerate(["Пуловер", "Тяга", "Махи"]):
            session.add(
                TemplateExercise(
                    template_id=tpl.id,
                    name=name,
                    position=i,
                    target_sets=3,
                    target_reps_min=8,
                    target_reps_max=12,
                    weight_step=2.5,
                )
            )
        await session.commit()

        live = await snapshot_live(session, crew.id)
        draft_data, errors = apply_ops(
            live, [{"op": "move_exercise", "ex_key": "Махи", "position": 1}]
        )
        assert errors == []
        row = await stage_op(
            session,
            admin_user_id=admin.id,
            action="program_edit",
            args={"crew_id": crew.id, "draft": draft_data, "base_sig": "x"},
            summary="edit",
        )
        html = await format_op_draft_html(session, row)
        assert "Черновик #" in html
        assert "Правка программы" in html or "программа" in html.lower()
        assert "Махи" in html or "порядок" in html.lower() or "→" in html

    await engine.dispose()
