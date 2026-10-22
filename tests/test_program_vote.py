"""Program vote enable/disable setting."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import Base
from app.services.program_vote import (
    SETTING_VOTE_ENABLED,
    is_program_vote_enabled,
    set_program_vote_enabled,
)


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as s:
        yield s
    await engine.dispose()


@pytest.mark.asyncio
async def test_vote_default_off(session: AsyncSession):
    assert await is_program_vote_enabled(session) is False


@pytest.mark.asyncio
async def test_vote_toggle(session: AsyncSession):
    assert await set_program_vote_enabled(session, True) is True
    await session.commit()
    assert await is_program_vote_enabled(session) is True
    assert await set_program_vote_enabled(session, False) is False
    await session.commit()
    assert await is_program_vote_enabled(session) is False
    from app.db.models import AppSetting

    row = await session.get(AppSetting, SETTING_VOTE_ENABLED)
    assert row is not None
    assert row.value == "0"


def test_draft_card_copy_depends_on_vote_flag():
    from app.handlers.agent import format_draft_card

    off = format_draft_card({"lines": []}, vote_enabled=False)
    assert "сразу" in off.lower()
    assert "голосован" not in off.lower()
    on = format_draft_card({"lines": []}, vote_enabled=True)
    assert "голосован" in on.lower()
