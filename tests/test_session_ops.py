"""Session list/close + stale thresholds."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import (
    Base,
    Difficulty,
    SessionSet,
    SessionStatus,
    User,
    WorkoutSession,
)
from app.services.agent.admin_tools import ADMIN_TOOL_NAMES, admin_close_session
from app.services.agent.context import AgentContext
from app.services.agent.tools import READ_ONLY_TOOLS, TOOLS_BY_NAME
from app.services.session_ops import (
    EMPTY_AUTO_CLOSE_HOURS,
    WITH_SETS_AUTO_CLOSE_HOURS,
    WITH_SETS_REMIND_HOURS,
    close_session,
    exercise_names_summary,
    list_sessions_for_user,
    session_age_hours,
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


def test_thresholds():
    assert EMPTY_AUTO_CLOSE_HOURS == 12.0
    assert WITH_SETS_REMIND_HOURS == 4.0
    assert WITH_SETS_AUTO_CLOSE_HOURS == 24.0


def test_tools_registered():
    assert "list_sessions" in TOOLS_BY_NAME
    assert "get_session" in TOOLS_BY_NAME
    assert "close_session" in TOOLS_BY_NAME
    assert "list_sessions" in READ_ONLY_TOOLS
    assert "get_session" in READ_ONLY_TOOLS
    assert "close_session" not in READ_ONLY_TOOLS
    assert "admin_close_session" in ADMIN_TOOL_NAMES


@pytest.mark.asyncio
async def test_user_list_and_close(session: AsyncSession):
    u = User(
        telegram_id=1,
        display_name="Илья",
        short_code="И",
        onboarding_done=True,
    )
    session.add(u)
    await session.flush()
    now = datetime.now(timezone.utc)
    empty = WorkoutSession(
        user_id=u.id,
        session_date=date.today(),
        status=SessionStatus.active,
        started_at=now - timedelta(hours=2),
    )
    session.add(empty)
    await session.flush()
    with_sets = WorkoutSession(
        user_id=u.id,
        session_date=date.today(),
        status=SessionStatus.active,
        started_at=now - timedelta(hours=5),
    )
    session.add(with_sets)
    await session.flush()
    session.add(
        SessionSet(
            session_id=with_sets.id,
            exercise_name="Жим",
            reps=8,
            weight=60,
            sets_count=1,
            difficulty=Difficulty.normal,
            volume=480,
            set_number=1,
        )
    )
    await session.commit()

    rows = await list_sessions_for_user(session, u.id, status="active")
    assert len(rows) == 2
    assert session_age_hours(with_sets) >= 4.9
    assert exercise_names_summary(with_sets) == ["Жим"]

    closed, err = await close_session(session, empty.id, owner_user_id=u.id)
    assert err is None
    assert closed is not None
    assert closed.status == SessionStatus.skipped

    closed2, err2 = await close_session(session, with_sets.id, owner_user_id=u.id)
    assert err2 is None
    assert closed2 is not None
    assert closed2.status == SessionStatus.finished

    # foreign close denied
    other = User(
        telegram_id=2, display_name="X", short_code="X", onboarding_done=True
    )
    session.add(other)
    await session.flush()
    foreign = WorkoutSession(
        user_id=other.id,
        session_date=date.today(),
        status=SessionStatus.active,
        started_at=now,
    )
    session.add(foreign)
    await session.commit()
    _, err3 = await close_session(session, foreign.id, owner_user_id=u.id)
    assert err3


@pytest.mark.asyncio
async def test_admin_close_any(session: AsyncSession):
    admin = User(
        telegram_id=9,
        display_name="Admin",
        short_code="A",
        onboarding_done=True,
        is_admin=True,
    )
    athlete = User(
        telegram_id=8,
        display_name="Максим",
        short_code="М",
        onboarding_done=True,
    )
    session.add_all([admin, athlete])
    await session.flush()
    ws = WorkoutSession(
        user_id=athlete.id,
        session_date=date.today(),
        status=SessionStatus.active,
        started_at=datetime.now(timezone.utc) - timedelta(hours=100),
    )
    session.add(ws)
    await session.commit()

    ctx = AgentContext(session=session, user=admin)
    out = await admin_close_session(ctx, {"session_id": ws.id})
    assert out.get("ok")
    await session.refresh(ws)
    assert ws.status == SessionStatus.skipped
