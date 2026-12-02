"""Admin broadcast controls: test divert to DM + force-send digests."""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import AppSetting, User
from app.db.session import SessionLocal
from app import ui_copy as ui

logger = logging.getLogger("gymflex.broadcast_admin")

SETTING_TEST_DM = "broadcast_test_dm_telegram_id"

FORCE_KINDS = {
    "rec": "Вечерняя сводка (факты)",
    "rai": "Вечерняя сводка + ИИ",
    "wg": "Неделя (общий чат / батч)",
    "wdm": "Неделя (мой личный разбор)",
    "art": "Статья в чат",
}


async def get_test_dm_telegram_id(session: AsyncSession | None = None) -> int | None:
    async def _load(s: AsyncSession) -> int | None:
        row = await s.get(AppSetting, SETTING_TEST_DM)
        if not row or not (row.value or "").strip():
            return None
        raw = row.value.strip()
        if raw in {"0", "off", "false", "-"}:
            return None
        try:
            tid = int(raw)
        except ValueError:
            return None
        return tid if tid != 0 else None

    if session is not None:
        return await _load(session)
    async with SessionLocal() as s:
        return await _load(s)


async def set_test_dm_telegram_id(session: AsyncSession, telegram_id: int | None) -> None:
    value = str(int(telegram_id)) if telegram_id else "0"
    row = await session.get(AppSetting, SETTING_TEST_DM)
    if row is None:
        session.add(AppSetting(key=SETTING_TEST_DM, value=value))
    else:
        row.value = value
    await session.commit()


async def resolve_outbound(
    session: AsyncSession,
    *,
    intended_chat_id: int,
    intended_label: str | None = None,
) -> tuple[int, str]:
    """If test divert on → admin DM + prefix; else original chat."""
    test_id = await get_test_dm_telegram_id(session)
    if test_id is None:
        return intended_chat_id, ""
    label = (intended_label or str(intended_chat_id)).strip()
    prefix = f"[TEST · было бы → {label}]\n\n"
    return test_id, prefix


async def send_with_divert(
    bot: Bot,
    session: AsyncSession,
    *,
    intended_chat_id: int,
    intended_label: str | None,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    parse_mode: str | None = None,
) -> int:
    """Send message honoring test divert. Returns actual chat_id used."""
    from app.services.telegram_safe import chunk_telegram_text

    chat_id, prefix = await resolve_outbound(
        session,
        intended_chat_id=intended_chat_id,
        intended_label=intended_label,
    )
    body = f"{prefix}{text}" if prefix else text
    chunks = chunk_telegram_text(body, limit=3500)
    if not chunks:
        chunks = [body or "—"]
    kwargs: dict[str, Any] = {}
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    if parse_mode is not None:
        kwargs["parse_mode"] = parse_mode
    for i, chunk in enumerate(chunks):
        # Keyboard only on last part
        kw = dict(kwargs)
        if i < len(chunks) - 1:
            kw.pop("reply_markup", None)
        await bot.send_message(chat_id, chunk, **kw)
    return chat_id


async def build_morning_text(
    bot: Bot,
    session: AsyncSession,
    day: date,
    *,
    crew_id: int | None = None,
) -> tuple[str, InlineKeyboardMarkup | None]:
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from app.db.models import Crew, CrewMember
    from app.services.reminders import WEEKDAY_NAMES, get_template_for_weekday
    from app.services.rotation import (
        MODE_ROTATION,
        crew_mode,
        next_rotation_template,
        reminder_allows,
    )

    if await crew_mode(session, crew_id) == MODE_ROTATION:
        crew = await session.get(Crew, crew_id) if crew_id is not None else None
        if crew is None or not reminder_allows(crew.reminder_weekdays, day.weekday()):
            return "Сегодня нет дня в графике — напоминание пустое.", None
        members = list(
            (
                await session.execute(
                    select(CrewMember)
                    .where(CrewMember.crew_id == crew.id)
                    .options(selectinload(CrewMember.user))
                )
            )
            .scalars()
            .all()
        )
        lines = [
            f"{ui.ICO_FIRE} Сегодня тренировка по ротации — у каждого свой следующий день."
        ]
        for member in members:
            user = member.user
            if user is None or not user.onboarding_done:
                continue
            nxt = await next_rotation_template(
                session, user_id=user.id, crew_id=crew.id
            )
            label = nxt.name if nxt else "дни не заданы"
            lines.append(f"• {user.display_name}: {label}")
        if len(lines) == 1:
            lines.append("Пока некому напомнить.")
        me = await bot.get_me()
        deep_link = f"https://t.me/{me.username}?start=workout"
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=ui.BTN_OPEN_BOT, url=deep_link)]]
        )
        lines.append("")
        lines.append("Логируем в личке с ботом кнопками.")
        return "\n".join(lines), kb

    template = await get_template_for_weekday(session, day.weekday(), crew_id=crew_id)
    if not template:
        return "Сегодня нет дня в графике — напоминание пустое.", None
    exercise_lines = "\n".join(
        f"• {ex.name} ({ex.target_sets}×{ex.target_reps_min}-{ex.target_reps_max})"
        for ex in template.exercises
    )
    me = await bot.get_me()
    deep_link = f"https://t.me/{me.username}?start=workout"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=ui.BTN_OPEN_BOT, url=deep_link)]]
    )
    text = (
        f"{ui.ICO_FIRE} Сегодня {WEEKDAY_NAMES[day.weekday()]} — {template.name}\n"
        f"#{template.hashtag}\n\n"
        f"{exercise_lines}\n\n"
        "Логируем в личке с ботом кнопками."
    )
    return text, kb


async def build_evening_fact(
    session: AsyncSession,
    day: date,
    *,
    crew_id: int | None = None,
) -> tuple[str, Any]:
    from sqlalchemy import select

    from app.db.models import SessionStatus, WorkoutSession
    from app.services.crew import crew_member_user_ids
    from app.services.history import format_missing_today
    from app.services.recap import build_group_recap
    from app.services.reminders import get_template_for_weekday
    from app.services.rotation import MODE_ROTATION, crew_mode, ordered_rotation_templates

    if crew_id is not None and await crew_mode(session, crew_id) == MODE_ROTATION:
        allowed = await crew_member_user_ids(session, crew_id)
        rows = list(
            (
                await session.execute(
                    select(WorkoutSession)
                    .where(
                        WorkoutSession.session_date == day,
                        WorkoutSession.status == SessionStatus.finished,
                        WorkoutSession.user_id.in_(allowed or [-1]),
                    )
                )
            )
            .scalars()
            .all()
        )
        used = {int(ws.template_id) for ws in rows if ws.template_id}
        if not used:
            return "Сегодня нет дня в графике — сводка пустая.", None
        days = await ordered_rotation_templates(session, crew_id)
        by_id = {t.id: t for t in days}
        parts: list[str] = []
        first = None
        for tid in used:
            tpl = by_id.get(tid)
            if tpl is None:
                continue
            if first is None:
                first = tpl
            parts.append(await build_group_recap(session, tpl, day, crew_id=crew_id))
        if not parts or first is None:
            return "Сегодня нет дня в графике — сводка пустая.", None
        return "\n\n".join(parts), first

    template = await get_template_for_weekday(session, day.weekday(), crew_id=crew_id)
    if not template:
        return "Сегодня нет дня в графике — сводка пустая.", None
    text = await build_group_recap(
        session, template, day, crew_id=crew_id
    )
    missing = await format_missing_today(
        session, day, template.id, crew_id=crew_id
    )
    if "Все онборждённые" not in missing and "уже залогировали" not in missing:
        text = f"{missing}\n\n{text}"
    return text, template


async def force_broadcast(
    bot: Bot,
    *,
    kind: str,
    target_chat_id: int,
    target_label: str,
    admin_user: User,
) -> str:
    """Force-send a digest to target_chat_id (no schedule/hour checks). Returns status text."""
    from sqlalchemy import select

    from app.services.coach_context import build_coach_context
    from app.services.nn_client import NnStatus, get_nn_status, request_coach
    from app.services.reminders import WEEKDAY_NAMES

    settings = get_settings()
    tz = ZoneInfo(settings.timezone)
    today = datetime.now(tz).date()

    async with SessionLocal() as session:
        from app.db.models import GroupChat as GC
        from app.services.crew import (
            crew_for_group_chat,
            crew_member_user_ids,
            ensure_crew_for_group,
        )

        crew_id = None
        group_row = (
            await session.execute(select(GC).where(GC.chat_id == target_chat_id))
        ).scalar_one_or_none()
        if group_row is not None:
            crew = await crew_for_group_chat(session, group_row)
            if crew is None:
                crew = await ensure_crew_for_group(session, group_row)
                await session.commit()
            crew_id = crew.id

        if kind == "rec":
            text, _ = await build_evening_fact(session, today, crew_id=crew_id)
            await bot.send_message(target_chat_id, text)
            return f"Отправлено: {FORCE_KINDS[kind]} → {target_label}"

        if kind == "rai":
            text, template = await build_evening_fact(session, today, crew_id=crew_id)
            if template is None:
                await bot.send_message(target_chat_id, text)
                return f"Отправлено (без ИИ, нет шаблона): → {target_label}"
            from app.services.ai_digests import (
                build_session_group_payload,
                pop_set_refs,
                render_set_refs,
                wants_session_group,
            )

            ai_block = None
            if await get_nn_status() == NnStatus.online:
                if crew_id is None:
                    return (
                        f"Для {FORCE_KINDS[kind]} нужен чат группы (тусовка). "
                        "Без crew не мешаем JSON всех атлетов."
                    )
                users = list(
                    (
                        await session.execute(
                            select(User).where(User.onboarding_done.is_(True))
                        )
                    ).scalars().all()
                )
                allowed = await crew_member_user_ids(session, crew_id)
                users = [u for u in users if u.id in allowed]
                athletes = [u for u in users if wants_session_group(u)]
                if athletes:
                    payload = await build_session_group_payload(
                        session,
                        day=today,
                        template=template,
                        athletes=athletes,
                        fact_recap=text,
                    )
                    refs = pop_set_refs(payload)
                    ai_block = await request_coach(
                        kind="session_group",
                        athlete=payload,
                        focus={"date": today.isoformat(), "force": True},
                        history=[],
                        user_id=None,
                        user_label="force",
                    )
                    if ai_block:
                        ai_block = render_set_refs(ai_block, refs)
            out = text
            if ai_block:
                safe_ai = ui.coach_pretty_html(ai_block.strip())
                await bot.send_message(target_chat_id, text)
                from app.services.telegram_safe import chunk_telegram_text

                ai_body = f"{ui.ICO_NN} Разбор ИИ\n{safe_ai}"
                for chunk in chunk_telegram_text(ai_body, limit=3500):
                    await bot.send_message(target_chat_id, chunk, parse_mode="HTML")
                return f"Отправлено: {FORCE_KINDS[kind]} → {target_label}"
            elif await get_nn_status() != NnStatus.online:
                out = f"{text}\n\n(ИИ офлайн — только факты)"
            await bot.send_message(target_chat_id, out)
            return f"Отправлено: {FORCE_KINDS[kind]} → {target_label}"

        if kind == "wg":
            if await get_nn_status() != NnStatus.online:
                return "ИИ офлайн — week_group не отправлен"
            from app.services.ai_digests import build_week_group_payload, wants_week_group

            users = list(
                (
                    await session.execute(
                        select(User).where(User.onboarding_done.is_(True))
                    )
                ).scalars().all()
            )
            if crew_id is not None:
                allowed = await crew_member_user_ids(session, crew_id)
                users = [u for u in users if u.id in allowed]
            else:
                return (
                    f"Для {FORCE_KINDS[kind]} нужен чат группы (тусовка). "
                    "Без crew не мешаем JSON всех атлетов."
                )
            athletes = [u for u in users if wants_week_group(u)] or users
            if not athletes:
                return "Нет атлетов для недельного батча"
            payload = await build_week_group_payload(session, athletes=athletes)
            raw = await request_coach(
                kind="week_group",
                athlete=payload,
                focus={"date": today.isoformat(), "force": True},
                history=[],
                user_id=None,
                user_label="force",
            )
            if not raw:
                return "LLM не ответил на week_group"
            body = (
                f"{ui.ICO_NN} Недельный разбор команды "
                f"({WEEKDAY_NAMES[today.weekday()]})\n\n{ui.coach_html(raw)}"
            )
            from app.services.telegram_safe import chunk_telegram_text

            for chunk in chunk_telegram_text(body, limit=3500):
                await bot.send_message(target_chat_id, chunk, parse_mode="HTML")
            return f"Отправлено: {FORCE_KINDS[kind]} → {target_label}"

        if kind == "wdm":
            if await get_nn_status() != NnStatus.online:
                return "ИИ офлайн — личный week не отправлен"
            ctx = await build_coach_context(session, admin_user.id, kind="week")
            raw = await request_coach(
                kind="week",
                athlete=ctx,
                focus={"force": True},
                history=[],
                user_id=admin_user.id,
                user_label=admin_user.short_code,
            )
            if not raw:
                return "LLM не ответил на week"
            body = f"{ui.ICO_NN} <b>Недельный разбор</b>\n\n{ui.coach_html(raw)}"
            from app.services.telegram_safe import chunk_telegram_text

            for chunk in chunk_telegram_text(body, limit=3500):
                await bot.send_message(target_chat_id, chunk, parse_mode="HTML")
            return f"Отправлено: {FORCE_KINDS[kind]} → {target_label}"

    return f"Неизвестный kind={kind}"
