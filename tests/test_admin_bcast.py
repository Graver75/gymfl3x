"""Admin broadcast + outbound op drafts and tools registry."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import Base, GroupChat, User
from app.services.agent.admin_bcast_ops import BCAST_ACTIONS
from app.services.agent.admin_ops import (
    ACTION_TITLES_RU,
    MUTATING_ACTIONS,
    apply_draft,
    format_op_draft_html,
    stage_op,
)
from app.services.agent.admin_tools import ADMIN_TOOL_NAMES, ADMIN_TOOL_PROGRESS_RU
from app.services.admin_outbound import mark_reply, row_to_dict, send_admin_message


def test_bcast_actions_registered():
    assert "article_create" in MUTATING_ACTIONS
    assert "send_message" in MUTATING_ACTIONS
    assert BCAST_ACTIONS <= MUTATING_ACTIONS
    for a in BCAST_ACTIONS:
        assert a in ACTION_TITLES_RU
    assert "admin_list_broadcasts" in ADMIN_TOOL_NAMES
    assert "admin_send_message" in ADMIN_TOOL_NAMES
    assert "admin_get_outbound" in ADMIN_TOOL_NAMES
    assert ADMIN_TOOL_PROGRESS_RU["admin_list_broadcasts"] == "рассылки"


@pytest.mark.asyncio
async def test_article_create_preview_and_apply():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as session:
        admin = User(
            telegram_id=1,
            display_name="Admin",
            short_code="Ad",
            onboarding_done=True,
            is_admin=True,
        )
        session.add(admin)
        await session.commit()

        draft = await stage_op(
            session,
            admin_user_id=admin.id,
            action="article_create",
            args={"title": "Тест статья", "brief": "про жим"},
            summary="create",
        )
        html = await format_op_draft_html(session, draft)
        assert "Было" in html and "Станет" in html
        assert "Тест статья" in html

        result = await apply_draft(session, draft)
        assert result.get("ok"), result
        await session.commit()
        assert result.get("topic_id")

    await engine.dispose()


@pytest.mark.asyncio
async def test_outbound_mark_reply():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    class _Msg:
        message_id = 77

    class _Bot:
        async def send_message(self, chat_id, text, **kwargs):
            return _Msg()

    async with factory() as session:
        admin = User(
            telegram_id=10,
            display_name="Admin",
            short_code="Ad",
            onboarding_done=True,
            is_admin=True,
        )
        athlete = User(
            telegram_id=20,
            display_name="Илья",
            short_code="Ил",
            onboarding_done=True,
        )
        session.add_all([admin, athlete])
        await session.commit()

        row = await send_admin_message(
            _Bot(),
            session,
            admin_user_id=admin.id,
            text="Привет",
            user_id=athlete.id,
        )
        assert row.status == "sent"
        assert row.tg_message_id == 77
        d = row_to_dict(row)
        assert d["dest_kind"] == "dm"

        hit = await mark_reply(
            session,
            chat_id=int(athlete.telegram_id),
            reply_to_message_id=77,
            reply_text="Ок, спасибо",
        )
        assert hit is not None
        assert hit.replied_at is not None
        assert "Ок" in (hit.reply_preview or "")

    await engine.dispose()


def test_admin_chat_presets_include_bcast():
    from app.services.agent.admin_chat_kb import ADMIN_CHAT_PRESETS, admin_chat_home_kb

    assert "bcast" in ADMIN_CHAT_PRESETS
    assert "chats" in ADMIN_CHAT_PRESETS
    data = [b.callback_data for r in admin_chat_home_kb().inline_keyboard for b in r]
    assert "adm:achat:q:bcast" in data
    assert "adm:achat:q:chats" in data
