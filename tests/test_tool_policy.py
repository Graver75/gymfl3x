"""Agent tool allowlists per place."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import Base
from app.services.agent.tool_policy import (
    PLACES,
    catalog_names,
    default_enabled,
    get_enabled,
    is_customized,
    place_from_kind,
    reset_place,
    resolve_allowed,
    set_tool_enabled,
)
from app.services.agent.tools import READ_ONLY_TOOLS


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as s:
        yield s
    await engine.dispose()


def test_place_from_kind():
    assert place_from_kind("chat") == "chat"
    assert place_from_kind("chat_group") == "chat_group"
    assert place_from_kind("chat_admin") == "chat_admin"
    assert place_from_kind("week") == "chat"


def test_defaults_cover_catalog():
    for place in PLACES:
        assert default_enabled(place) == catalog_names(place)
        assert len(default_enabled(place)) > 0


@pytest.mark.asyncio
async def test_get_enabled_without_key_is_default(session: AsyncSession):
    for place in PLACES:
        enabled = await get_enabled(session, place)
        assert enabled == default_enabled(place)
        assert not await is_customized(session, place)


@pytest.mark.asyncio
async def test_toggle_off_and_reset(session: AsyncSession):
    place = "chat"
    name = "open_draft"
    assert name in await get_enabled(session, place)

    after = await set_tool_enabled(session, place, name, False)
    await session.commit()
    assert name not in after
    assert await is_customized(session, place)
    assert name not in await get_enabled(session, place)

    await reset_place(session, place)
    await session.commit()
    assert not await is_customized(session, place)
    assert name in await get_enabled(session, place)


def test_resolve_advice_intersects_readonly():
    enabled = {"get_program", "open_draft", "add_exercise", "search_exercises"}
    advice = resolve_allowed("chat", enabled, allow_mutate=False)
    assert advice == {"get_program", "search_exercises"}
    assert advice <= set(READ_ONLY_TOOLS)

    edit = resolve_allowed("chat", enabled, allow_mutate=True)
    assert edit == enabled


def test_resolve_admin_ignores_readonly_filter():
    # Admin tools are not in READ_ONLY_TOOLS; mutate flag must not empty the set.
    from app.services.agent.admin_tools import ADMIN_TOOL_NAMES

    sample = set(list(ADMIN_TOOL_NAMES)[:5])
    assert sample
    out = resolve_allowed("chat_admin", sample, allow_mutate=False)
    assert out == sample
    out2 = resolve_allowed("chat_admin", sample, allow_mutate=True)
    assert out2 == sample


def test_resolve_drops_unknown_names():
    enabled = {"get_program", "not_a_real_tool_xyz"}
    out = resolve_allowed("chat", enabled, allow_mutate=True)
    assert out == {"get_program"}
