"""Callbacks for AI agent draft apply / discard / quick replies."""

from __future__ import annotations

import asyncio
import logging

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery

from app import ui_copy as ui
from app.db.models import AgentDraft
from app.db.session import SessionLocal
from app.keyboards import agent_draft_kb
from app.services.agent.apply import apply_agent_draft, discard_agent_draft
from app.services.agent.drafts import base_dict, draft_dict
from app.services.agent.quick_btns import get_quick_reply
from app.services.program_proposal import compute_diff
from app.services.users import get_or_create_user
from app.states import AdminSG, CoachSG

logger = logging.getLogger("gymflex.handlers.agent")

router = Router(name="agent")
# Callbacks work in private and group (draft card / vote apply / quick replies).


def format_draft_card(
    diff: dict,
    *,
    title: str = "Черновик программы",
    vote_enabled: bool = False,
) -> str:
    """Human-readable draft card: main changes first, skip incidental reorders."""
    body = format_agent_diff_html(diff)
    if not body:
        body = "Новая программа готова к применению."
    if vote_enabled:
        tip = (
            "Жми «Применить» — в тусовке уйдёт на голосование, "
            "solo применится сразу."
        )
    else:
        tip = "Жми «Применить» — программа обновится сразу."
    return (
        f"{ui.ICO_NN} <b>{ui.esc(title)}</b>\n\n"
        f"{body}\n\n"
        f"<i>{tip}</i>"
    )


def format_agent_diff_html(diff: dict) -> str:
    """Pretty diff for agent card — grouped by day, skip incidental reorders."""
    from app.services.program_diff_format import format_agent_card_body

    return format_agent_card_body(diff, html=True)


async def send_draft_card(bot, chat_id: int, draft_id: int, diff: dict) -> None:
    vote_enabled = False
    try:
        from app.services.program_vote import is_program_vote_enabled

        async with SessionLocal() as session:
            vote_enabled = await is_program_vote_enabled(session)
    except Exception:
        logger.exception("draft card: vote setting read failed")
    await bot.send_message(
        chat_id,
        format_draft_card(diff, vote_enabled=vote_enabled),
        reply_markup=agent_draft_kb(draft_id),
    )


@router.callback_query(F.data.regexp(r"^agent:apply:\d+$"))
async def agent_apply(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    draft_id = int(callback.data.split(":")[-1])
    # Answer immediately — Telegram callbacks expire ~10s
    try:
        await callback.answer("Применяю…")
    except Exception:
        pass

    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        draft = await session.get(AgentDraft, draft_id)
        if draft is None or int(draft.user_id) != int(user.id):
            await _edit_apply_result(
                callback,
                "⚠️ Черновик не найден.",
            )
            return
        if draft.status == "applied":
            await _edit_apply_result(
                callback,
                f"{ui.ICO_DONE} Этот черновик уже применён "
                f"(или ушёл на голосование в тусовку).",
            )
            return
        if draft.status not in {"open", "submitted"}:
            await _edit_apply_result(
                callback,
                "⚠️ Черновик закрыт.",
            )
            return
        try:
            result = await apply_agent_draft(
                session,
                draft,
                user,
                bot=callback.bot,
                origin_chat_id=callback.message.chat.id,
            )
            await session.commit()
        except Exception:
            logger.exception("agent apply failed draft=%s", draft_id)
            await session.rollback()
            await _edit_apply_result(
                callback,
                "⚠️ Не удалось применить — база занята. "
                "Нажми «Применить» ещё раз через пару секунд.",
            )
            return

    if not result.get("ok"):
        await _edit_apply_result(
            callback,
            f"⚠️ {ui.esc(result.get('message') or 'Не удалось.')}",
        )
        return

    mode = result.get("mode")
    diff = result.get("diff") or {}
    summary = format_agent_diff_html(diff)
    if mode == "group_direct":
        from app.services.program_update_notify import origin_ack

        # Same text the group chat got. If this callback already is that
        # chat, origin_ack is the only copy — notify did not send another.
        text = origin_ack(
            {
                "text": result.get("notice_html")
                or (
                    f"{ui.ICO_DONE} <b>Программа тусовки обновлена</b>\n\n"
                    f"{summary}\n\n"
                    "Голосование выкл. — изменения уже в программе."
                ),
                "sent": bool(result.get("notice_sent")),
                "inplace": bool(result.get("notice_inplace")),
            }
        )
    elif mode == "group_vote":
        text = (
            f"{ui.ICO_DONE} <b>Отправлено на голосование в тусовку</b>\n\n"
            f"{summary}\n\n"
            "Программа в боте пока не менялась — ждут голоса участников "
            "в групповом чате (все «Да»)."
        )
    elif mode == "group_vote_amend":
        kept = int(result.get("votes_kept") or 0)
        stale_n = int(result.get("votes_stale") or 0)
        note = (
            f"Прошлые «Да» нужно подтвердить ({stale_n})."
            if stale_n
            else (
                f"Голоса сохранены: {kept}."
                if kept
                else "Голоса пока пустые."
            )
        )
        text = (
            f"{ui.ICO_DONE} <b>Голосование обновлено</b>\n\n"
            f"{summary}\n\n"
            f"{note} Карточка в чате тусовки — та же."
        )
    elif mode == "new_solo":
        text = (
            f"{ui.ICO_DONE} <b>Новая программа создана и активна</b>\n\n"
            f"{summary}\n\n"
            f"Смотри в «{ui.BTN_PROGRAM}»."
        )
    else:
        text = (
            f"{ui.ICO_DONE} <b>Программа обновлена</b>\n\n"
            f"{summary}\n\n"
            f"Смотри в «{ui.BTN_PROGRAM}»."
        )
    await _edit_apply_result(callback, text)


async def _edit_apply_result(callback: CallbackQuery, text: str) -> None:
    if callback.message is None:
        return
    try:
        await callback.message.edit_text(text, reply_markup=None)
    except Exception:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        try:
            await callback.message.answer(text)
        except Exception:
            logger.exception("agent apply result send failed")


@router.callback_query(F.data.regexp(r"^agent:discard:\d+$"))
async def agent_discard(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    draft_id = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        draft = await session.get(AgentDraft, draft_id)
        if draft is None or int(draft.user_id) != int(user.id):
            await callback.answer("Черновик не найден", show_alert=True)
            return
        await discard_agent_draft(session, draft)
        await session.commit()
    await callback.answer("Отменено")
    try:
        await callback.message.edit_text(f"{ui.ICO_DONE} Черновик отменён.")
    except Exception:
        await callback.message.answer("Черновик отменён.")


@router.callback_query(F.data.regexp(r"^agent:edit:\d+$"))
async def agent_edit(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    draft_id = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        draft = await session.get(AgentDraft, draft_id)
        if draft is None or int(draft.user_id) != int(user.id):
            await callback.answer("Черновик не найден", show_alert=True)
            return
        if draft.status == "submitted":
            draft.status = "open"
            await session.commit()
        data = draft_dict(draft)
        base = base_dict(draft)
        diff = compute_diff(base, data)
    await state.set_state(CoachSG.chatting)
    await callback.answer()
    lines = diff.get("lines") or []
    preview = "\n".join(f"· {x}" for x in lines[:10]) or "Черновик открыт."
    await callback.message.answer(
        f"Продолжай править в чате.\n\nСейчас в черновике:\n{preview}"
    )


@router.callback_query(F.data.regexp(r"^ag:qb:\d+$"))
async def agent_quick_reply(callback: CallbackQuery, state: FSMContext) -> None:
    """Inline quick-reply from GF_BTNS — re-run agent with suggested question."""
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    btn_id = int(callback.data.rsplit(":", 1)[-1])
    async with SessionLocal() as session:
        row = await get_quick_reply(session, btn_id)
        if row is None:
            await callback.answer("Кнопка устарела", show_alert=True)
            return
        chat_id = callback.message.chat.id
        if int(row.chat_id) != int(chat_id):
            await callback.answer("Кнопка не из этого чата", show_alert=True)
            return
        question = (row.question or "").strip()
        kind = (row.kind or "chat").strip() or "chat"
        group_chat_db_id = row.group_chat_db_id
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        user_id = int(user.id)
        await session.commit()

    if not question:
        await callback.answer("Пустой ответ", show_alert=True)
        return

    try:
        await callback.answer()
    except Exception:
        pass
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    # Private chat: keep FSM so typed follow-ups still work
    if callback.message.chat.type == "private":
        try:
            if kind == "chat_admin":
                await state.set_state(AdminSG.ai_chat)
            elif kind == "chat":
                await state.set_state(CoachSG.chatting)
        except Exception:
            pass

    from app.services.coach_delivery import run_coach_and_reply

    await callback.message.answer(f"↪️ {question}")
    waiting = await callback.message.answer(
        f"{ui.ICO_NN} Админ-агент · старт…"
        if kind == "chat_admin"
        else f"{ui.ICO_NN} {ui.LABEL_NN_COACH} · старт…"
    )
    run_kind = kind if kind in {"chat", "chat_group", "chat_admin"} else "chat"
    asyncio.create_task(
        run_coach_and_reply(
            bot=callback.bot,
            chat_id=chat_id,
            user_id=user_id,
            kind=run_kind,
            question=question,
            waiting_message=waiting,
            group_chat_db_id=group_chat_db_id,
        )
    )


@router.callback_query(F.data.regexp(r"^agu:\d+:\d+$"))
async def agent_ask_choice(callback: CallbackQuery) -> None:
    """Button answer for a paused ask_user. Only the asking user can resume it."""
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    try:
        _, run_s, idx_s = callback.data.split(":")
        paused_id = int(run_s)
        option_index = int(idx_s)
    except ValueError:
        await callback.answer("Кнопка устарела", show_alert=True)
        return

    from sqlalchemy import select

    from app.db.models import AgentPausedRun, User
    from app.services.agent.live import actor_may_answer
    from app.services.coach_ask import resume_ask_and_reply

    async with SessionLocal() as session:
        row = await session.get(AgentPausedRun, paused_id)
        if row is None or row.status != "waiting":
            await callback.answer("Вопрос уже закрыт", show_alert=True)
            return
        if int(row.chat_id) != int(callback.message.chat.id):
            await callback.answer("Кнопка не из этого чата", show_alert=True)
            return
        actor = (
            await session.execute(
                select(User).where(User.telegram_id == callback.from_user.id)
            )
        ).scalar_one_or_none()
        if actor is None or not actor_may_answer(
            asker_user_id=int(row.user_id), actor_user_id=int(actor.id)
        ):
            await callback.answer("Это вопрос не тебе", show_alert=False)
            return
        import json

        try:
            options = json.loads(row.options_json or "[]")
        except Exception:
            options = []
        if not isinstance(options, list) or option_index < 0 or option_index >= len(options):
            await callback.answer("Нет такого варианта", show_alert=True)
            return
        answer = str(options[option_index])

    try:
        await callback.answer(answer[:40])
    except Exception:
        pass
    waiting = None
    try:
        line = f"{ui.ICO_NN} {ui.LABEL_NN_COACH} · продолжаю…"
        if callback.message.chat.type in {"group", "supergroup"}:
            waiting = await callback.message.reply(line)
        else:
            waiting = await callback.message.answer(line)
    except Exception:
        logger.debug("ask button waiting message failed", exc_info=True)
    asyncio.create_task(
        resume_ask_and_reply(
            bot=callback.bot,
            paused_id=paused_id,
            source="button",
            answer_text=answer,
            option_index=option_index,
            waiting_message=waiting,
        )
    )
