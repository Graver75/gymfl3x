"""Persona resolution + prompt assembly (tone split from CORE_RULES)."""

from __future__ import annotations

import re

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import Base, BotPersona, Crew, CrewChat, CrewKind, GroupChat, User
from app.services.coach_prompts import (
    CORE_RULES,
    DEFAULT_TASKS,
    NO_FABRICATION,
    resolve_system_prompt_for,
)
from app.services.personas import (
    ensure_persona_seeds,
    resolve_persona,
    set_crew_persona,
    set_default_female_persona,
    set_default_persona,
    set_group_persona,
    set_user_persona,
)


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as s:
        await ensure_persona_seeds(s)
        yield s
    await engine.dispose()


def test_core_and_tasks_have_no_bender_tone():
    blob = CORE_RULES + "\n" + "\n".join(DEFAULT_TASKS.values())
    assert "Бендер" not in blob
    assert not re.search(r"едк", blob, re.I)
    assert not re.search(r"сарказм", blob, re.I)


@pytest.mark.asyncio
async def test_resolve_explicit_user_slug(session: AsyncSession):
    u = User(
        telegram_id=1,
        display_name="Pete",
        short_code="P",
        onboarding_done=True,
        sex="male",
        persona_slug="coach",
    )
    session.add(u)
    await session.commit()
    pv = await resolve_persona(session, kind="chat", user_id=u.id)
    assert pv.slug == "coach"


@pytest.mark.asyncio
async def test_resolve_female_default_bestie(session: AsyncSession):
    u = User(
        telegram_id=2,
        display_name="Ann",
        short_code="A",
        onboarding_done=True,
        sex="female",
        persona_slug=None,
    )
    session.add(u)
    await session.commit()
    pv = await resolve_persona(session, kind="chat", user_id=u.id)
    assert pv.slug == "bestie"


@pytest.mark.asyncio
async def test_resolve_male_default_bender(session: AsyncSession):
    u = User(
        telegram_id=3,
        display_name="Bob",
        short_code="B",
        onboarding_done=True,
        sex="male",
        persona_slug=None,
    )
    session.add(u)
    await session.commit()
    pv = await resolve_persona(session, kind="week", user_id=u.id)
    assert pv.slug == "bender"


@pytest.mark.asyncio
async def test_resolve_group_persona(session: AsyncSession):
    g = GroupChat(chat_id=-1001, title="Hall", persona_slug="bestie")
    session.add(g)
    await session.commit()
    pv = await resolve_persona(
        session, kind="session_group", group_chat_id=g.id
    )
    assert pv.slug == "bestie"


@pytest.mark.asyncio
async def test_resolve_crew_persona_overrides_group(session: AsyncSession):
    g = GroupChat(chat_id=-1010, title="Hall", persona_slug="bender")
    c = Crew(name="A", kind=CrewKind.group, persona_slug="bestie")
    session.add_all([g, c])
    await session.flush()
    session.add(CrewChat(crew_id=c.id, group_chat_id=g.id))
    await session.commit()
    pv = await resolve_persona(
        session, kind="session_group", group_chat_id=g.id
    )
    assert pv.slug == "bestie"
    pv2 = await resolve_persona(
        session, kind="chat_group", crew_id=c.id
    )
    assert pv2.slug == "bestie"


@pytest.mark.asyncio
async def test_inactive_slug_falls_back(session: AsyncSession):
    custom = BotPersona(
        slug="dead",
        title="Dead",
        style_text="x" * 40,
        is_builtin=False,
        is_active=False,
    )
    session.add(custom)
    u = User(
        telegram_id=4,
        display_name="X",
        short_code="X",
        onboarding_done=True,
        persona_slug="dead",
    )
    session.add(u)
    await session.commit()
    pv = await resolve_persona(session, kind="chat", user_id=u.id)
    assert pv.slug == "bender"
    assert pv.slug != "dead"


@pytest.mark.asyncio
async def test_prompt_assembly_bestie_no_bender(session: AsyncSession):
    from app.services.personas import get_persona_by_slug, persona_view

    row = await get_persona_by_slug(session, "bestie", active_only=True)
    assert row is not None
    pv = persona_view(row)
    system = await resolve_system_prompt_for("chat", session, persona=pv)
    assert "Бендер" not in system
    assert "bestie" in system.lower() or "Bestie" in system
    assert system.count(NO_FABRICATION.strip().split("\n")[0]) >= 1
    assert NO_FABRICATION in system
    # NO_FABRICATION wraps both ends
    assert system.startswith(NO_FABRICATION) or system.startswith(NO_FABRICATION[:20])
    assert system.count(NO_FABRICATION) == 2
    assert "Личность и тон" in system
    # CORE_RULES fragment present
    assert "Gymflex" in system or "фитнес" in system.lower()


@pytest.mark.asyncio
async def test_set_user_and_group_persona(session: AsyncSession):
    u = User(
        telegram_id=5,
        display_name="U",
        short_code="U",
        onboarding_done=True,
    )
    g = GroupChat(chat_id=-1002, title="G")
    session.add_all([u, g])
    await session.commit()
    c = Crew(name="GCrew", kind=CrewKind.group)
    session.add(c)
    await session.flush()
    session.add(CrewChat(crew_id=c.id, group_chat_id=g.id))
    await session.commit()
    await set_user_persona(session, u.id, "coach")
    await set_crew_persona(session, c.id, "bestie")
    await session.refresh(u)
    await session.refresh(c)
    await session.refresh(g)
    assert u.persona_slug == "coach"
    assert c.persona_slug == "bestie"
    assert g.persona_slug == "bestie"  # mirrored
    await set_group_persona(session, g.id, "coach")
    await session.refresh(c)
    assert c.persona_slug == "coach"
    await set_user_persona(session, u.id, None)
    await session.refresh(u)
    assert u.persona_slug is None


@pytest.mark.asyncio
async def test_set_defaults(session: AsyncSession):
    assert await set_default_persona(session, "coach") == "coach"
    assert await set_default_female_persona(session, "bender") == "bender"
    u = User(
        telegram_id=6,
        display_name="F",
        short_code="F",
        onboarding_done=True,
        sex="female",
    )
    session.add(u)
    await session.commit()
    pv = await resolve_persona(session, kind="chat", user_id=u.id)
    assert pv.slug == "bender"
