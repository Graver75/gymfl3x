"""Resume a coach turn that paused on ask_user, and deliver the final reply."""

from __future__ import annotations

import logging
from typing import Any

from aiogram import Bot
from aiogram.types import Message

from app import ui_copy as ui
from app.db.session import SessionLocal
from app.services.nn_dialog import append_dialog_turn
from app.services.user_actions import log_action

logger = logging.getLogger("gymflex.coach.ask")


async def dismiss_waiting(waiting_message: Message | None) -> None:
    if waiting_message is None:
        return
    try:
        await waiting_message.delete()
    except Exception:
        try:
            await waiting_message.edit_text("Жду ответ…")
        except Exception:
            pass


async def _store_dialog_pair(
    *,
    kind: str,
    user_id: int,
    group_chat_db_id: int | None,
    user_text: str,
    assistant_text: str,
) -> None:
    try:
        async with SessionLocal() as session:
            if kind == "chat_group" and group_chat_db_id is not None:
                from app.services.nn_group_dialog import append_group_turn

                await append_group_turn(
                    session,
                    group_chat_db_id,
                    role="user",
                    content=user_text,
                    author_user_id=user_id,
                )
                await append_group_turn(
                    session,
                    group_chat_db_id,
                    role="assistant",
                    content=assistant_text,
                )
            else:
                await append_dialog_turn(
                    session,
                    user_id,
                    role="user",
                    content=user_text,
                    kind=kind,
                )
                await append_dialog_turn(
                    session,
                    user_id,
                    role="assistant",
                    content=assistant_text,
                    kind=kind,
                )
            await session.commit()
    except Exception:
        logger.exception("Dialog history save failed")


async def remember_ask_turn(
    *,
    kind: str,
    user_id: int,
    group_chat_db_id: int | None,
    question: str | None,
    ask_text: str | None,
) -> None:
    await _store_dialog_pair(
        kind=kind,
        user_id=user_id,
        group_chat_db_id=group_chat_db_id,
        user_text=(question or "").strip() or "…",
        assistant_text=(ask_text or "").strip() or "Уточни, пожалуйста.",
    )


async def _close_ask_bubble(bot: Bot, row, *, note: str | None) -> None:
    if row is None or not row.ask_message_id or not row.chat_id:
        return
    text = (row.question or "").strip()
    if note:
        text = f"{text}\n\n{note}".strip()
    try:
        await bot.edit_message_text(
            text[:4000],
            chat_id=int(row.chat_id),
            message_id=int(row.ask_message_id),
            reply_markup=None,
            parse_mode=None,
        )
    except Exception:
        try:
            await bot.edit_message_reply_markup(
                chat_id=int(row.chat_id),
                message_id=int(row.ask_message_id),
                reply_markup=None,
            )
        except Exception:
            logger.debug("ask bubble close failed", exc_info=True)


async def deliver_finished_agent(
    *,
    bot: Bot,
    chat_id: int,
    user_id: int,
    kind: str,
    waiting_message: Message | None,
    raw: str,
    question: str | None,
    result: Any,
    group_chat_db_id: int | None,
    group_crew_id: int | None,
    reply_to_message_id: int | None,
    message_thread_id: int | None,
    history_user_text: str,
) -> None:
    """HTML cards, tool footer, buttons and draft card — same pieces as a normal reply."""
    from app.services.agent.quick_btns import (
        MAX_BTNS_ADMIN,
        heuristic_buttons,
        parse_gf_btns,
    )

    agent_actions = list(getattr(result, "actions", None) or [])
    agent_tool_trace = list(getattr(result, "tool_trace", None) or [])
    agent_followups = list(getattr(result, "followups", None) or [])
    agent_panel = getattr(result, "panel", None)
    agent_op_draft_id = getattr(result, "op_draft_id", None)
    submitted_draft_id = getattr(result, "submitted_draft_id", None)

    raw, model_btns = parse_gf_btns(
        raw,
        max_btns=MAX_BTNS_ADMIN if kind == "chat_admin" else None,
    )
    quick_btn_specs: list[dict[str, str]] = []
    if submitted_draft_id and kind != "chat_admin":
        quick_btn_specs = []
    elif kind == "chat_admin":
        from app.services.agent.admin_chat_kb import (
            heuristic_admin_buttons,
            merge_admin_followups,
            panel_from_tools,
        )

        quick_btn_specs = merge_admin_followups(
            tool_followups=agent_followups,
            model_btns=model_btns,
            heuristic=(
                None
                if agent_followups
                else heuristic_admin_buttons(reply_text=raw or "", question=question)
            ),
        )
        agent_panel = panel_from_tools(agent_tool_trace, explicit=agent_panel)
    else:
        from app.services.agent.quick_btns import drop_vote_buttons
        from app.services.program_vote import is_program_vote_enabled

        try:
            async with SessionLocal() as vs:
                vote_on = await is_program_vote_enabled(vs)
        except Exception:
            vote_on = False
        if not model_btns:
            quick_btn_specs = heuristic_buttons(
                reply_text=raw or "",
                question=question,
                has_submitted_draft=False,
                vote_enabled=vote_on,
            )
        else:
            quick_btn_specs = model_btns
        if not vote_on:
            quick_btn_specs = drop_vote_buttons(quick_btn_specs)

    history_assistant = raw or ""
    if agent_actions:
        action_note = "; ".join(agent_actions[:8])
        if len(agent_actions) > 8:
            action_note += f"; +{len(agent_actions) - 8}"
        history_assistant = f"{history_assistant}\n\n[действия: {action_note}]"
    await _store_dialog_pair(
        kind=kind,
        user_id=user_id,
        group_chat_db_id=group_chat_db_id,
        user_text=history_user_text,
        assistant_text=history_assistant,
    )

    pretty_kinds = {
        "chat",
        "chat_group",
        "session",
        "week",
        "month",
        "exercise",
        "session_group",
        "week_group",
    }
    safe = ui.coach_pretty_html(raw) if kind in pretty_kinds else ui.coach_html(raw)
    body = safe
    tools_footer_plain = ""
    if agent_tool_trace:
        from app.services.agent.tools_footer import (
            format_agent_tools_footer,
            format_agent_tools_footer_plain,
        )

        tools_footer = format_agent_tools_footer(agent_tool_trace)
        tools_footer_plain = format_agent_tools_footer_plain(agent_tool_trace)
        if tools_footer:
            body = f"{body}\n\n{tools_footer}"

    reply_markup = None
    if kind == "chat_admin":
        try:
            from app.services.agent.admin_chat_kb import (
                FOLLOWUP_PER_ROW,
                admin_chat_reply_kb,
            )
            from app.services.agent.quick_btns import quick_reply_rows, store_quick_replies

            quick_rows = []
            if quick_btn_specs:
                async with SessionLocal() as session:
                    rows = await store_quick_replies(
                        session,
                        user_id=user_id,
                        chat_id=chat_id,
                        buttons=quick_btn_specs,
                        kind=kind,
                        max_btns=9,
                    )
                    await session.commit()
                    quick_rows = quick_reply_rows(rows, per_row=FOLLOWUP_PER_ROW)
            reply_markup = admin_chat_reply_kb(
                quick_rows,
                panel=agent_panel,
                op_draft_id=agent_op_draft_id,
            )
        except Exception:
            logger.exception("Admin chat keyboard failed")
            reply_markup = None
    elif quick_btn_specs:
        try:
            from app.services.agent.quick_btns import quick_replies_kb, store_quick_replies

            async with SessionLocal() as session:
                rows = await store_quick_replies(
                    session,
                    user_id=user_id,
                    chat_id=chat_id,
                    buttons=quick_btn_specs,
                    kind=kind,
                    group_chat_db_id=group_chat_db_id,
                    crew_id=group_crew_id,
                )
                await session.commit()
                reply_markup = quick_replies_kb(rows)
        except Exception:
            logger.exception("Quick reply buttons store failed")
            reply_markup = None

    if kind == "chat_admin" and agent_op_draft_id is not None:
        try:
            from app.services.agent.admin_ops import format_op_draft_html, get_draft

            async with SessionLocal() as session:
                drow = await get_draft(session, int(agent_op_draft_id))
                if drow is not None and drow.status == "open":
                    card = await format_op_draft_html(session, drow)
                    body = f"{body}\n\n<blockquote>{card}</blockquote>"
        except Exception:
            logger.debug("op draft preview failed", exc_info=True)

    from app.services.telegram_safe import chunk_telegram_text

    chunks = chunk_telegram_text(body, limit=3500) or [body or "…"]
    sent_plain = False
    if waiting_message is not None:
        try:
            await waiting_message.edit_text(chunks[0], reply_markup=reply_markup)
        except Exception as send_exc:
            logger.warning("Coach HTML send failed, plain fallback: %s", send_exc)
            plain = ui.coach_plain(raw)
            if tools_footer_plain:
                plain = f"{plain}\n\n{tools_footer_plain}"
            if len(plain) > 3900:
                plain = plain[:3890] + "…"
            await waiting_message.edit_text(
                plain, reply_markup=reply_markup, parse_mode=None
            )
            sent_plain = True
            chunks = []
    else:
        from app.services.agent.live import send_threaded

        try:
            await send_threaded(
                bot,
                chat_id,
                chunks[0],
                kind=kind,
                reply_to_message_id=reply_to_message_id,
                message_thread_id=message_thread_id,
            )
        except Exception:
            await bot.send_message(chat_id, ui.coach_plain(raw)[:3900], parse_mode=None)
            chunks = []

    if not sent_plain:
        from app.services.agent.live import thread_kwargs

        extra_kw: dict[str, Any] = {}
        if kind == "chat_group":
            extra_kw = thread_kwargs(
                kind=kind,
                reply_to_message_id=reply_to_message_id,
                message_thread_id=message_thread_id,
            )
        for extra in chunks[1:]:
            try:
                await bot.send_message(chat_id, extra, **extra_kw)
            except Exception:
                try:
                    await bot.send_message(
                        chat_id, ui.coach_plain(extra), parse_mode=None
                    )
                except Exception:
                    break

    if kind != "chat_admin" and submitted_draft_id:
        try:
            from app.db.models import AgentDraft
            from app.handlers.agent import send_draft_card
            from app.services.agent.drafts import base_dict, draft_dict
            from app.services.program_proposal import compute_diff

            async with SessionLocal() as session:
                draft_row = await session.get(AgentDraft, submitted_draft_id)
                if draft_row is not None and draft_row.status == "submitted":
                    diff = compute_diff(base_dict(draft_row), draft_dict(draft_row))
                    await send_draft_card(bot, chat_id, draft_row.id, diff)
        except Exception:
            logger.exception("Agent draft card send failed")

    await log_action(
        user_id,
        "coach.chat_group" if kind == "chat_group" else "coach.chat",
        detail=(question or history_user_text or "")[:120] or None,
    )


async def resume_ask_and_reply(
    *,
    bot: Bot,
    paused_id: int,
    source: str,
    answer_text: str | None,
    option_index: int | None,
    waiting_message: Message | None = None,
) -> None:
    """Feed the answer into the paused tool call and send the final coach reply."""
    from app.db.models import AgentPausedRun
    from app.services.agent.live import answer_tool_payload
    from app.services.agent.loop import continue_paused_agent
    from app.services.coach_delivery import _ThrottledProgress, _agent_fail_user_text
    from app.services.telegram_safe import typing_indicator

    async with SessionLocal() as session:
        row = await session.get(AgentPausedRun, int(paused_id))
    if row is None:
        return
    note = None
    if source == "timeout":
        note = "Время вышло — продолжаю без ответа."
    elif answer_text:
        note = f"→ {answer_text}"
    await _close_ask_bubble(bot, row, note=note)

    chat_id = int(row.chat_id)
    kind = row.kind or "chat"
    if waiting_message is None and source == "timeout":
        try:
            from app.services.agent.live import send_threaded

            waiting_message = await send_threaded(
                bot,
                chat_id,
                f"{ui.ICO_NN} {ui.LABEL_NN_COACH} · продолжаю без ответа…",
                kind=kind,
                reply_to_message_id=row.reply_to_message_id,
                message_thread_id=row.message_thread_id,
            )
        except Exception:
            logger.debug("timeout waiting message failed", exc_info=True)
            waiting_message = None

    on_progress = (
        _ThrottledProgress(waiting_message) if waiting_message is not None else None
    )
    payload = answer_tool_payload(
        source=source,
        text=answer_text,
        option_index=option_index,
    )
    try:
        async with typing_indicator(bot, chat_id):
            result = await continue_paused_agent(
                paused_id=int(paused_id),
                answer_payload=payload,
                bot=bot,
                on_progress=on_progress,
            )
    except Exception:
        logger.exception("resume ask failed run=%s", paused_id)
        result = None

    if result is not None and getattr(result, "status", None) == "waiting_user":
        await dismiss_waiting(waiting_message)
        return
    if result is None or (
        result.status == "error" and (result.error or "") == "ask_closed"
    ):
        await dismiss_waiting(waiting_message)
        return
    raw = (result.text or "").strip()
    if result.status != "ok" or not raw:
        fail = _agent_fail_user_text(getattr(result, "error", None))
        if waiting_message is not None:
            try:
                await waiting_message.edit_text(fail)
                return
            except Exception:
                pass
        try:
            await bot.send_message(chat_id, fail)
        except Exception:
            logger.debug("resume fail notice failed", exc_info=True)
        return

    history_user = (
        "Не дождался ответа на вопрос."
        if source == "timeout"
        else (answer_text or "").strip() or "…"
    )
    try:
        await deliver_finished_agent(
            bot=bot,
            chat_id=chat_id,
            user_id=int(row.user_id),
            kind=kind,
            waiting_message=waiting_message,
            raw=raw,
            question=row.source_question,
            result=result,
            group_chat_db_id=row.group_chat_db_id,
            group_crew_id=row.default_crew_id,
            reply_to_message_id=row.reply_to_message_id,
            message_thread_id=row.message_thread_id,
            history_user_text=history_user,
        )
    except Exception:
        logger.exception("resume delivery failed run=%s", paused_id)
        if waiting_message is not None:
            try:
                await waiting_message.edit_text(
                    ui.coach_plain(raw)[:3900], parse_mode=None
                )
            except Exception:
                pass


async def maybe_resume_ask_from_message(
    message: Message,
    *,
    accept_new_question: bool = True,
) -> str:
    """stop | continue | force_new. See coach_delivery callers."""
    import asyncio

    from sqlalchemy import select

    from app.db.models import User
    from app.services.agent.live import decide_text_for_pending

    if message.from_user is None:
        return "continue"
    text = (message.text or "").strip()
    if not text:
        return "continue"
    reply_id = None
    if message.reply_to_message is not None:
        reply_id = message.reply_to_message.message_id
    async with SessionLocal() as session:
        user = (
            await session.execute(
                select(User).where(User.telegram_id == message.from_user.id)
            )
        ).scalar_one_or_none()
        if user is None:
            return "continue"
        decision = await decide_text_for_pending(
            session,
            user_id=int(user.id),
            chat_id=int(message.chat.id),
            message_thread_id=getattr(message, "message_thread_id", None),
            text=text,
            reply_to_message_id=reply_id,
            accept_new_question=accept_new_question,
        )
        await session.commit()
    if decision.action in {"none", ""}:
        return "continue"
    if decision.action == "superseded":
        return "force_new"
    if decision.action == "cancel":
        notice = decision.notice or "Ок, вопрос снимаю."
        try:
            if message.chat.type in {"group", "supergroup"}:
                await message.reply(notice)
            else:
                await message.answer(notice)
        except Exception:
            logger.debug("cancel notice failed", exc_info=True)
        return "stop"
    if decision.action != "resume" or decision.paused_id is None:
        return "continue"

    waiting = None
    try:
        line = f"{ui.ICO_NN} {ui.LABEL_NN_COACH} · продолжаю…"
        if message.chat.type in {"group", "supergroup"}:
            waiting = await message.reply(line)
        else:
            waiting = await message.answer(line)
    except Exception:
        logger.debug("resume waiting message failed", exc_info=True)
    asyncio.create_task(
        resume_ask_and_reply(
            bot=message.bot,
            paused_id=int(decision.paused_id),
            source="text",
            answer_text=decision.answer_text,
            option_index=decision.option_index,
            waiting_message=waiting,
        )
    )
    return "stop"


async def expire_due_asks(bot: Bot) -> None:
    """Resume asks nobody answered. The waiting-row claim makes this idempotent."""
    from app.services.agent.live import list_due_ask_ids

    try:
        ids = await list_due_ask_ids()
    except Exception:
        logger.exception("list due asks failed")
        return
    for paused_id in ids:
        try:
            await resume_ask_and_reply(
                bot=bot,
                paused_id=paused_id,
                source="timeout",
                answer_text=None,
                option_index=None,
            )
        except Exception:
            logger.exception("ask timeout resume failed run=%s", paused_id)
