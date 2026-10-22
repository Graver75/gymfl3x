"""AI quota: scope, remaining, block, pack grant, month bounds."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import Base, CoachUsageLog, Crew, CrewChat, CrewKind, GroupChat, User
from app.services.ai_quota import (
    GROUP_QUOTA_KINDS,
    QuotaScope,
    backfill_group_crew_ids,
    check_quota,
    ensure_quota_settings,
    get_default_crew,
    get_default_solo,
    grant_pack,
    month_bounds,
    resolve_scope,
    set_month_limit,
    set_quota_enforced,
    snapshot_for,
    used_this_month,
)


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as s:
        await ensure_quota_settings(s)
        yield s
    await engine.dispose()


async def _user(session: AsyncSession, tg: int = 1) -> User:
    u = User(
        telegram_id=tg,
        display_name=f"U{tg}",
        short_code=f"U{tg}"[:8],
        onboarding_done=True,
    )
    session.add(u)
    await session.commit()
    await session.refresh(u)
    return u


async def _crew(session: AsyncSession, name: str = "Crew") -> Crew:
    c = Crew(name=name, kind=CrewKind.group)
    session.add(c)
    await session.commit()
    await session.refresh(c)
    return c


async def _log(
    session: AsyncSession,
    *,
    kind: str,
    user_id: int | None = None,
    crew_id: int | None = None,
    quota_cost: int = 0,
    prompt: int = 0,
    output: int = 0,
    created_at: datetime | None = None,
) -> None:
    row = CoachUsageLog(
        status="ok",
        kind=kind,
        user_id=user_id,
        crew_id=crew_id,
        quota_cost=quota_cost,
        prompt_tokens=prompt,
        output_tokens=output,
    )
    session.add(row)
    await session.flush()
    if created_at is not None:
        row.created_at = created_at
    await session.commit()


def test_month_bounds_key_and_window():
    start, end, key = month_bounds("Europe/Moscow")
    assert len(key) == 7 and key[4] == "-"
    assert start.tzinfo is not None and end.tzinfo is not None
    assert end > start
    assert (end - start) >= timedelta(days=28)


@pytest.mark.asyncio
async def test_group_kind_resolves_crew(session: AsyncSession):
    u = await _user(session)
    c = await _crew(session)
    for kind in GROUP_QUOTA_KINDS:
        scope = await resolve_scope(
            session, kind=kind, user_id=u.id, crew_id=c.id
        )
        assert scope == QuotaScope("crew", c.id)


@pytest.mark.asyncio
async def test_chat_kind_resolves_user(session: AsyncSession):
    u = await _user(session)
    scope = await resolve_scope(session, kind="chat", user_id=u.id)
    assert scope == QuotaScope("user", u.id)
    scope2 = await resolve_scope(session, kind="session", user_id=u.id)
    assert scope2 == QuotaScope("user", u.id)


@pytest.mark.asyncio
async def test_remaining_limit_pack_used(session: AsyncSession):
    u = await _user(session)
    await set_month_limit(session, QuotaScope("user", u.id), 1000)
    await grant_pack(session, QuotaScope("user", u.id), 500, reason="test")
    await _log(session, kind="chat", user_id=u.id, quota_cost=400)
    snap = await snapshot_for(session, QuotaScope("user", u.id))
    assert snap.limit == 1000
    assert snap.pack == 500
    assert snap.used == 400
    assert snap.remaining == 1100


@pytest.mark.asyncio
async def test_block_when_exhausted(session: AsyncSession):
    u = await _user(session)
    await set_month_limit(session, QuotaScope("user", u.id), 100)
    await _log(session, kind="chat", user_id=u.id, quota_cost=100)
    ok, reason, snap = await check_quota(
        session, kind="chat", user_id=u.id
    )
    assert ok is False
    assert reason == "ai_quota"
    assert snap is not None and snap.remaining == 0


@pytest.mark.asyncio
async def test_grant_pack_unblocks(session: AsyncSession):
    u = await _user(session)
    await set_month_limit(session, QuotaScope("user", u.id), 50)
    await _log(session, kind="chat", user_id=u.id, quota_cost=50)
    ok, _, _ = await check_quota(session, kind="chat", user_id=u.id)
    assert ok is False
    await grant_pack(session, QuotaScope("user", u.id), 200, reason="buy")
    ok2, reason2, snap = await check_quota(session, kind="chat", user_id=u.id)
    assert ok2 is True
    assert reason2 is None
    assert snap is not None and snap.remaining == 200


@pytest.mark.asyncio
async def test_token_fallback_when_quota_zero(session: AsyncSession):
    u = await _user(session)
    await set_month_limit(session, QuotaScope("user", u.id), 10_000)
    await _log(
        session,
        kind="chat",
        user_id=u.id,
        quota_cost=0,
        prompt=30,
        output=20,
    )
    used = await used_this_month(session, QuotaScope("user", u.id))
    assert used == 50


@pytest.mark.asyncio
async def test_crew_usage_not_counted_on_user(session: AsyncSession):
    u = await _user(session)
    c = await _crew(session)
    await set_month_limit(session, QuotaScope("user", u.id), 1000)
    await set_month_limit(session, QuotaScope("crew", c.id), 5000)
    await _log(
        session,
        kind="session_group",
        user_id=u.id,
        crew_id=c.id,
        quota_cost=900,
    )
    # Legacy group row without crew_id must not hit the user budget
    await _log(
        session,
        kind="article",
        user_id=u.id,
        crew_id=None,
        quota_cost=8000,
    )
    await _log(session, kind="chat", user_id=u.id, quota_cost=10)
    assert await used_this_month(session, QuotaScope("user", u.id)) == 10
    assert await used_this_month(session, QuotaScope("crew", c.id)) == 900
    ok, _, snap = await check_quota(
        session, kind="session_group", user_id=u.id, crew_id=c.id
    )
    assert ok is True
    assert snap is not None and snap.scope.kind == "crew"


@pytest.mark.asyncio
async def test_enforcement_off_always_ok(session: AsyncSession):
    u = await _user(session)
    await set_month_limit(session, QuotaScope("user", u.id), 1)
    await _log(session, kind="chat", user_id=u.id, quota_cost=100)
    await set_quota_enforced(session, False)
    ok, reason, _ = await check_quota(session, kind="chat", user_id=u.id)
    assert ok is True and reason is None


@pytest.mark.asyncio
async def test_defaults_seeded(session: AsyncSession):
    assert await get_default_solo(session) == 2_000_000
    assert await get_default_crew(session) == 5_000_000


@pytest.mark.asyncio
async def test_backfill_group_crew_ids(session: AsyncSession):
    u = await _user(session)
    c = await _crew(session)
    g = GroupChat(chat_id=-1001, title="G")
    session.add(g)
    await session.flush()
    session.add(CrewChat(crew_id=c.id, group_chat_id=g.id))
    await session.commit()
    await _log(
        session,
        kind="session_group",
        user_id=u.id,
        crew_id=None,
        quota_cost=777,
    )
    n = await backfill_group_crew_ids(session)
    assert n == 1
    assert await used_this_month(session, QuotaScope("crew", c.id)) == 777
    assert await used_this_month(session, QuotaScope("user", u.id)) == 0
