"""BotErrorLog persistence + admin list/get tools."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import Base, BotErrorLog, User
from app.services.agent.admin_tools import (
    ADMIN_TOOL_NAMES,
    ADMIN_TOOL_PROGRESS_RU,
    admin_clear_errors,
    admin_delete_error,
    admin_get_error,
    admin_list_errors,
)
from app.services.agent.context import AgentContext
from app.services.bot_errors import (
    MAX_KEEP,
    clear_bot_errors,
    delete_bot_error,
    extract_update_context,
    get_bot_error,
    list_bot_errors,
    record_bot_error,
)


@pytest.mark.asyncio
async def test_record_list_get_and_prune():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as session:
        user = User(
            telegram_id=42,
            display_name="Илья",
            short_code="Ил",
            onboarding_done=True,
        )
        session.add(user)
        await session.commit()

        update = SimpleNamespace(
            callback_query=SimpleNamespace(
                data="adm:home",
                from_user=SimpleNamespace(id=42),
                message=SimpleNamespace(chat=SimpleNamespace(id=99)),
            ),
            message=None,
            edited_message=None,
            inline_query=None,
        )
        ctx = extract_update_context(update)
        assert ctx["update_kind"] == "callback_query"
        assert ctx["telegram_id"] == 42
        assert ctx["callback_data"] == "adm:home"

        try:
            raise ValueError("boom overview")
        except ValueError as exc:
            row = await record_bot_error(session, exc=exc, update=update)
        assert row is not None
        assert row.exc_type == "ValueError"
        assert "boom" in (row.message or "")
        assert row.user_id == user.id
        assert row.telegram_id == 42
        assert row.callback_data == "adm:home"
        assert row.traceback and "ValueError" in row.traceback

        rows, total = await list_bot_errors(session, limit=10)
        assert total == 1
        assert rows[0].id == row.id
        got = await get_bot_error(session, row.id)
        assert got is not None
        assert got.message == row.message

        # prune keeps last MAX_KEEP
        for i in range(MAX_KEEP + 5):
            try:
                raise RuntimeError(f"x{i}")
            except RuntimeError as exc:
                await record_bot_error(session, exc=exc, update=None)
        n = int(
            (
                await session.execute(
                    select(func.count()).select_from(BotErrorLog)
                )
            ).scalar_one()
            or 0
        )
        assert n <= MAX_KEEP

    await engine.dispose()


@pytest.mark.asyncio
async def test_admin_list_and_get_error_tools():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as session:
        try:
            raise KeyError("missing")
        except KeyError as exc:
            row = await record_bot_error(session, exc=exc)

        assert "admin_list_errors" in ADMIN_TOOL_NAMES
        assert "admin_get_error" in ADMIN_TOOL_NAMES
        assert ADMIN_TOOL_PROGRESS_RU["admin_list_errors"] == "ошибки бота"

        admin = User(
            telegram_id=1, display_name="Admin", short_code="Ad", onboarding_done=True,
            is_admin=True,
        )
        session.add(admin)
        await session.commit()

        ctx = AgentContext(session=session, user=admin)
        listed = await admin_list_errors(ctx, {"limit": 5, "since_hours": 24})
        assert listed.get("ok")
        assert listed.get("total", 0) >= 1
        assert listed.get("panel") == "errors"
        assert any(e.get("id") == row.id for e in listed.get("errors") or [])

        detail = await admin_get_error(ctx, {"error_id": row.id})
        assert detail.get("ok")
        assert detail.get("exc_type") == "KeyError"
        assert detail.get("traceback")
        assert detail.get("panel") == "errors"

        missing = await admin_get_error(ctx, {"error_id": 999999})
        assert not missing.get("ok")

        assert "admin_delete_error" in ADMIN_TOOL_NAMES
        assert "admin_clear_errors" in ADMIN_TOOL_NAMES
        deleted = await admin_delete_error(ctx, {"error_id": row.id})
        assert deleted.get("ok")
        assert deleted.get("deleted_id") == row.id
        assert await get_bot_error(session, row.id) is None

        # seed two more and clear all
        for msg in ("a", "b"):
            try:
                raise RuntimeError(msg)
            except RuntimeError as exc:
                await record_bot_error(session, exc=exc)
        cleared = await admin_clear_errors(ctx, {})
        assert cleared.get("ok")
        assert int(cleared.get("deleted") or 0) >= 2
        rows, total = await list_bot_errors(session, limit=10, since_hours=None)
        assert total == 0
        assert rows == []

    await engine.dispose()


@pytest.mark.asyncio
async def test_delete_and_clear_service():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as session:
        try:
            raise ValueError("one")
        except ValueError as exc:
            row = await record_bot_error(session, exc=exc)
        assert await delete_bot_error(session, row.id) is True
        assert await delete_bot_error(session, row.id) is False

        for i in range(3):
            try:
                raise RuntimeError(f"c{i}")
            except RuntimeError as exc:
                await record_bot_error(session, exc=exc)
        n = await clear_bot_errors(session)
        assert n == 3
        assert (await clear_bot_errors(session)) == 0

    await engine.dispose()
