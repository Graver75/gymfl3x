from __future__ import annotations

import asyncio
import logging
import time

from aiogram import Bot, F, Router
from aiogram.filters import ChatMemberUpdatedFilter, IS_MEMBER, IS_NOT_MEMBER
from aiogram.types import ChatMemberUpdated, Message
from sqlalchemy import select

from app.config import get_settings
from app.db.models import GroupChat, User
from app.db.session import SessionLocal
from app import ui_copy as ui
from app.services.coach_delivery import format_nn_status_line, run_coach_and_reply
from app.services.crew import crew_member_user_ids, ensure_crew_for_group, is_member
from app.services.group_address import (
    message_addresses_bot,
    message_mentions_bot,
    strip_bot_mention,
)
from app.services.nn_client import NnStatus, get_nn_status

logger = logging.getLogger("gymflex.handlers.group")

router = Router(name="group")

CHAT_COOLDOWN_SEC = 8
# (telegram_chat_id, telegram_user_id) -> monotonic ts
_group_chat_last: dict[tuple[int, int], float] = {}


@router.my_chat_member(ChatMemberUpdatedFilter(IS_NOT_MEMBER >> IS_MEMBER))
async def bot_added_to_group(event: ChatMemberUpdated, bot: Bot) -> None:
    chat = event.chat
    if chat.type not in {"group", "supergroup"}:
        return

    settings = get_settings()
    async with SessionLocal() as session:
        existing = (
            await session.execute(select(GroupChat).where(GroupChat.chat_id == chat.id))
        ).scalar_one_or_none()
        if existing:
            existing.active = True
            existing.title = chat.title
        else:
            session.add(
                GroupChat(
                    chat_id=chat.id,
                    title=chat.title,
                    reminder_hour=settings.reminder_hour,
                    recap_hour=settings.recap_hour,
                    active=True,
                )
            )
        await session.commit()
        # Bind crew (1 chat = 1 crew)
        group = (
            await session.execute(select(GroupChat).where(GroupChat.chat_id == chat.id))
        ).scalar_one()
        await ensure_crew_for_group(session, group)
        await session.commit()

    try:
        await bot.send_message(
            chat.id,
            f"{ui.ICO_FIRE} Gymflex на связи.\n"
            "Вечером пришлю сводку в формате #деньспины.\n"
            "Утреннее напоминание можно включить в админке (Часы).\n"
            "Логируйте подходы в личке с ботом.\n"
            "Ответьте на моё сообщение или упомяните меня — "
            "помогу с программой всей тусовки.",
        )
    except Exception:
        pass


@router.my_chat_member(ChatMemberUpdatedFilter(IS_MEMBER >> IS_NOT_MEMBER))
async def bot_removed_from_group(event: ChatMemberUpdated) -> None:
    chat = event.chat
    if chat.type not in {"group", "supergroup"}:
        return
    async with SessionLocal() as session:
        existing = (
            await session.execute(select(GroupChat).where(GroupChat.chat_id == chat.id))
        ).scalar_one_or_none()
        if existing:
            existing.active = False
            await session.commit()


@router.message(F.chat.type.in_({"group", "supergroup"}), F.text)
async def group_addressed_to_bot(message: Message, bot: Bot) -> None:
    """Reply to bot or @mention → chat_group agent turn for the crew.

    Also stamps admin-outbound replied_at when the reply targets a sent DM/group
    blast — must stay in this handler (not a separate reply-only handler), or
    aiogram would consume every group reply and the agent would never run.
    """
    if message.from_user is None or not (message.text or "").strip():
        return

    raw_text = (message.text or "").strip()
    if message.reply_to_message is not None:
        try:
            from app.services.admin_outbound import mark_reply

            async with SessionLocal() as session:
                hit = await mark_reply(
                    session,
                    chat_id=int(message.chat.id),
                    reply_to_message_id=int(message.reply_to_message.message_id),
                    reply_text=raw_text,
                )
                if hit is not None:
                    await session.commit()
        except Exception:
            logger.debug("group outbound reply mark failed", exc_info=True)

    me = await bot.get_me()
    bot_username = getattr(me, "username", None)
    addressed = message_addresses_bot(
        message, bot_id=me.id, bot_username=bot_username
    )
    from app.services.coach_ask import maybe_resume_ask_from_message

    # The asking user can answer without a new @mention. Someone else is ignored.
    # A new question that does not address the bot leaves the question open.
    ask_mode = await maybe_resume_ask_from_message(
        message, accept_new_question=addressed
    )
    mentioned = message_mentions_bot(
        message, bot_id=me.id, bot_username=bot_username
    )
    reply_id = (
        int(message.reply_to_message.message_id)
        if message.reply_to_message is not None
        else None
    )
    draft_match = None
    # Plain chatter is not a draft turn. Replies and @mentions might be.
    if addressed or mentioned or reply_id is not None:
        try:
            from app.services.program_draft_edit import resolve_draft_turn

            async with SessionLocal() as session:
                draft_match = await resolve_draft_turn(
                    session,
                    chat_id=int(message.chat.id),
                    text=strip_bot_mention(raw_text, bot_username),
                    reply_to_message_id=reply_id,
                    mentioned=mentioned,
                    is_private=False,
                )
        except Exception:
            logger.debug("draft turn resolve failed", exc_info=True)
    if ask_mode == "stop":
        return
    if ask_mode != "force_new" and not addressed and draft_match is None:
        return

    text = strip_bot_mention(message.text or "", bot_username)
    if draft_match is not None:
        from app.services.program_draft_edit import is_draft_approval

        if is_draft_approval(text):
            await _ack_group_draft_approval(message, int(draft_match.draft_id))
            return

    if not text:
        try:
            await message.reply(
                "Да, я здесь. Напиши вопрос после упоминания, "
                f"например: @{bot_username or 'bot'} что по программе?"
            )
        except Exception:
            pass
        return

    key = (int(message.chat.id), int(message.from_user.id))
    now = time.monotonic()
    last = _group_chat_last.get(key, 0.0)
    if last and (now - last) < CHAT_COOLDOWN_SEC:
        wait = int(CHAT_COOLDOWN_SEC - (now - last)) + 1
        try:
            await message.reply(f"Подожди ещё {wait} с перед следующим вопросом.")
        except Exception:
            pass
        return

    status = await get_nn_status()
    if status != NnStatus.online:
        try:
            await message.reply(
                f"{format_nn_status_line(status)}\nЧат недоступен — нейросеть офлайн."
            )
        except Exception:
            pass
        return

    async with SessionLocal() as session:
        group = (
            await session.execute(
                select(GroupChat).where(GroupChat.chat_id == message.chat.id)
            )
        ).scalar_one_or_none()
        if group is None or not group.active:
            logger.warning(
                "group mention ignored: chat_id=%s active=%s title=%r",
                message.chat.id,
                getattr(group, "active", None),
                getattr(message.chat, "title", None),
            )
            try:
                await message.reply(
                    "Я вижу упоминание, но этот чат ещё не подключён к Gymflex.\n"
                    "Выгони меня и добавь снова — или напиши админу бота."
                )
            except Exception:
                pass
            return

        user = (
            await session.execute(
                select(User).where(User.telegram_id == message.from_user.id)
            )
        ).scalar_one_or_none()
        if user is None:
            try:
                await message.reply(
                    "Сначала зайди в личку с ботом и пройди онбординг."
                )
            except Exception:
                pass
            return

        crew = await ensure_crew_for_group(session, group)
        if not await is_member(session, crew.id, user.id):
            # Soft-add if they are in Telegram group (probe may lag)
            member_ids = await crew_member_user_ids(session, crew.id)
            if user.id not in member_ids:
                from app.services.crew import add_member

                await add_member(session, crew.id, user.id)
                await session.commit()

        user_id = user.id
        group_db_id = group.id

    _group_chat_last[key] = now
    logger.info(
        "group chat_group start chat_id=%s user_id=%s q=%r",
        message.chat.id,
        user_id,
        text[:80],
    )

    waiting = await message.reply(f"{ui.ICO_NN} {ui.LABEL_NN_COACH} · старт…")
    asyncio.create_task(
        run_coach_and_reply(
            bot=bot,
            chat_id=message.chat.id,
            user_id=user_id,
            kind="chat_group",
            question=text,
            waiting_message=waiting,
            group_chat_db_id=group_db_id,
            program_draft_id=(
                int(draft_match.draft_id) if draft_match is not None else None
            ),
            user_message_id=int(message.message_id),
        )
    )


async def _ack_group_draft_approval(message: Message, draft_id: int) -> None:
    """«Остальное да» — vote if a choice is open, otherwise point at «Принять»."""
    from app.db.models import ProgramDraft
    from app.services.program_draft_edit import approval_reply, record_draft_approval
    from app.services.users import get_or_create_user

    if message.from_user is None:
        return
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            message.from_user.id,
            message.from_user.full_name or "Athlete",
        )
        if not user.onboarding_done:
            try:
                await message.reply("Сначала зайди в личку с ботом и пройди онбординг.")
            except Exception:
                pass
            return
        draft = await session.get(ProgramDraft, int(draft_id))
        if draft is None:
            return
        recorded = await record_draft_approval(
            session, draft=draft, user=user, bot=message.bot
        )
        await session.commit()
        name = draft.name or "вариант"
        voted = bool(recorded.get("voted"))
    try:
        await message.reply(approval_reply(name, voted=voted), parse_mode="HTML")
    except Exception:
        logger.debug("draft approval reply failed", exc_info=True)
