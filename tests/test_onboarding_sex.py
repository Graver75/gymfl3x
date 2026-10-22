"""Chat onboarding must require sex before onboarding_done."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import Base, User
from app.services.agent.context import AgentContext
from app.services.agent.loop import ONBOARDING_BLOCK
from app.services.agent.tools import TOOLS_BY_NAME


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as s:
        yield s
    await engine.dispose()


def test_onboarding_block_mentions_sex():
    low = ONBOARDING_BLOCK.lower()
    assert "пол" in low or "sex" in low
    assert "male" in low or "female" in low or "м/ж" in low


@pytest.mark.asyncio
async def test_update_profile_blocks_without_sex(session: AsyncSession):
    u = User(
        telegram_id=101,
        display_name="Athlete",
        short_code="T",
        onboarding_done=False,
    )
    session.add(u)
    await session.commit()
    ctx = AgentContext(session=session, user=u)
    handler = TOOLS_BY_NAME["update_profile"].handler
    out = await handler(
        ctx,
        {
            "display_name": "Анна",
            "body_weight": 58,
            "experience_months": 6,
        },
    )
    assert out.get("ok") is True
    assert out.get("onboarding_done") is False
    assert out.get("just_finished_onboarding") is False
    assert "sex" in (out.get("missing") or [])
    assert u.onboarding_done is False


@pytest.mark.asyncio
async def test_update_profile_finishes_with_female_sex(session: AsyncSession):
    u = User(
        telegram_id=102,
        display_name="Athlete",
        short_code="T2",
        onboarding_done=False,
    )
    session.add(u)
    await session.commit()
    ctx = AgentContext(session=session, user=u)
    handler = TOOLS_BY_NAME["update_profile"].handler
    out = await handler(
        ctx,
        {
            "display_name": "Анна",
            "body_weight": 58,
            "experience_months": 6,
            "sex": "female",
        },
    )
    assert out.get("ok") is True
    assert out.get("onboarding_done") is True
    assert out.get("just_finished_onboarding") is True
    assert "sex" not in (out.get("missing") or [])
    assert u.sex == "female"
    assert u.onboarding_done is True


@pytest.mark.asyncio
async def test_get_profile_missing_sex(session: AsyncSession):
    u = User(
        telegram_id=103,
        display_name="Маша",
        short_code="M",
        body_weight=55,
        experience_months=3,
        onboarding_done=False,
        sex=None,
    )
    session.add(u)
    await session.commit()
    ctx = AgentContext(session=session, user=u)
    out = await TOOLS_BY_NAME["get_profile"].handler(ctx, {})
    assert out.get("ok") is True
    missing = (out.get("profile") or {}).get("missing") or []
    assert "sex" in missing
