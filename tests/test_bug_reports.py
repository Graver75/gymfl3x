"""User bug reports + ALWAYS_ON report_bug."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import Base, User
from app.services.agent.tools import ALWAYS_ON_TOOLS, TOOLS_BY_NAME
from app.services.agent.tool_policy import resolve_allowed
from app.services.bug_reports import (
    close_bug_report,
    create_bug_report,
    get_bug_report,
    list_bug_reports,
    row_to_detail,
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


def test_report_bug_always_on():
    assert "report_bug" in ALWAYS_ON_TOOLS
    assert "report_bug" in TOOLS_BY_NAME
    advice = resolve_allowed(
        "chat",
        {"get_program"},
        allow_mutate=False,
    )
    # policy alone — no report_bug; loop merges ALWAYS_ON
    assert "report_bug" not in advice
    merged = advice | set(ALWAYS_ON_TOOLS)
    assert "report_bug" in merged


@pytest.mark.asyncio
async def test_create_list_get_close(session: AsyncSession):
    u = User(
        telegram_id=42,
        display_name="Ilya",
        short_code="Il",
        onboarding_done=True,
    )
    session.add(u)
    await session.flush()

    row = await create_bug_report(
        session,
        user=u,
        description="Кнопка Админка не открывается с первого раза",
        title="Админка double-tap",
        kind="chat_group",
        chat_id=-100123,
        context={"kind": "chat_group", "dialog_tail": [{"role": "user", "content": "баг"}]},
    )
    await session.commit()
    assert row.id
    assert row.status == "open"

    rows, total = await list_bug_reports(session, status="open")
    assert total == 1
    assert rows[0].id == row.id

    detail = row_to_detail(await get_bug_report(session, row.id))
    assert detail["title"] == "Админка double-tap"
    assert detail["context"]["kind"] == "chat_group"

    closed = await close_bug_report(session, row.id, admin_user_id=u.id)
    await session.commit()
    assert closed is not None
    assert closed.status == "closed"
    open_rows, open_total = await list_bug_reports(session, status="open")
    assert open_total == 0
    assert open_rows == []
