from __future__ import annotations

import logging
from datetime import date, datetime
from zoneinfo import ZoneInfo

from aiogram import Bot
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import Settings
from app.db.models import GroupChat, RecapSent, ScheduleDay, WorkoutTemplate
from app.db.session import SessionLocal
from app.services.broadcast_admin import (
    build_evening_fact,
    send_with_divert,
)
from app import ui_copy as ui

logger = logging.getLogger("gymflex.reminders")

WEEKDAY_NAMES = (
    "понедельник",
    "вторник",
    "среда",
    "четверг",
    "пятница",
    "суббота",
    "воскресенье",
)


async def get_template_for_weekday(
    session: AsyncSession,
    weekday: int,
    *,
    crew_id: int | None = None,
    on_date: date | None = None,
) -> WorkoutTemplate | None:
    # One-day override (agent override_today) wins over weekly schedule
    if crew_id is not None and on_date is not None:
        from app.db.models import CrewDayOverride

        ov = (
            await session.execute(
                select(CrewDayOverride)
                .where(
                    CrewDayOverride.crew_id == crew_id,
                    CrewDayOverride.override_date == on_date,
                )
                .options(
                    selectinload(CrewDayOverride.template).selectinload(
                        WorkoutTemplate.exercises
                    )
                )
            )
        ).scalar_one_or_none()
        if ov is not None:
            return ov.template  # may be None → rest
    q = (
        select(ScheduleDay)
        .where(ScheduleDay.weekday == weekday)
        .options(selectinload(ScheduleDay.template).selectinload(WorkoutTemplate.exercises))
    )
    if crew_id is not None:
        q = q.where(ScheduleDay.crew_id == crew_id)
    result = await session.execute(q)
    day = result.scalar_one_or_none()
    return day.template if day else None


async def _already_sent(session: AsyncSession, chat_id: int, day: date, kind: str) -> bool:
    result = await session.execute(
        select(RecapSent).where(
            RecapSent.chat_id == chat_id,
            RecapSent.recap_date == day,
            RecapSent.kind == kind,
        )
    )
    return result.scalar_one_or_none() is not None


async def _mark_sent(session: AsyncSession, chat_id: int, day: date, kind: str) -> None:
    if await _already_sent(session, chat_id, day, kind):
        return
    session.add(RecapSent(chat_id=chat_id, recap_date=day, kind=kind))
    await session.commit()


async def send_evening_recaps(bot: Bot, settings: Settings) -> None:
    from app.services.crew import crew_for_group_chat, ensure_crew_for_group
    from app.services.scheduled_tasks import is_cancelled_today

    if await is_cancelled_today("recap"):
        logger.info("evening recap skipped — cancelled today")
        return

    tz = ZoneInfo(settings.timezone)
    now = datetime.now(tz)
    today = now.date()

    async with SessionLocal() as session:
        groups = (
            await session.execute(select(GroupChat).where(GroupChat.active.is_(True)))
        ).scalars().all()

        for group in groups:
            hour = group.recap_hour if group.recap_hour is not None else settings.recap_hour
            if now.hour != hour:
                continue
            if await _already_sent(session, group.chat_id, today, "recap"):
                continue
            crew = await crew_for_group_chat(session, group)
            if crew is None:
                crew = await ensure_crew_for_group(session, group)
                await session.commit()
            text, template = await build_evening_fact(
                session, today, crew_id=crew.id
            )
            if template is None:
                continue
            out = text
            try:
                from app.services.ai_digests import append_session_group_ai

                ai_block = await append_session_group_ai(
                    bot,
                    session,
                    group=group,
                    day=today,
                    template=template,
                    fact_text=text,
                )
                if ai_block:
                    safe_ai = ui.coach_pretty_html(ai_block)
                    try:
                        await send_with_divert(
                            bot,
                            session,
                            intended_chat_id=group.chat_id,
                            intended_label=group.title or str(group.chat_id),
                            text=text,
                        )
                        await send_with_divert(
                            bot,
                            session,
                            intended_chat_id=group.chat_id,
                            intended_label=group.title or str(group.chat_id),
                            text=f"{ui.ICO_NN} Разбор ИИ\n{safe_ai}",
                            parse_mode="HTML",
                        )
                        await _mark_sent(session, group.chat_id, today, "recap")
                        continue
                    except Exception:
                        logger.exception(
                            "evening recap split send failed chat=%s", group.chat_id
                        )
                        out = f"{text}\n\n{ui.ICO_NN} Разбор ИИ\n{safe_ai}"
            except Exception:
                logger.exception("session_group AI failed")
            try:
                await send_with_divert(
                    bot,
                    session,
                    intended_chat_id=group.chat_id,
                    intended_label=group.title or str(group.chat_id),
                    text=out,
                )
                await _mark_sent(session, group.chat_id, today, "recap")
            except Exception:
                logger.exception("evening recap failed chat=%s", group.chat_id)
                continue


async def maybe_send_live_recap(bot: Bot, session: AsyncSession, settings: Settings, day: date) -> None:
    _ = (bot, session, settings, day)


async def send_morning_reminders(bot: Bot, settings: Settings) -> None:
    """Group morning reminder — only when morning_reminder_enabled (opt-in)."""
    from app.services.broadcast_admin import build_morning_text
    from app.services.crew import crew_for_group_chat, ensure_crew_for_group
    from app.services.scheduled_tasks import is_cancelled_today
    from app.services.user_actions import log_action
    from app.db.models import CrewMember, User

    if await is_cancelled_today("reminder"):
        logger.info("morning reminder skipped — cancelled today")
        return

    tz = ZoneInfo(settings.timezone)
    now = datetime.now(tz)
    today = now.date()

    async with SessionLocal() as session:
        groups = (
            await session.execute(select(GroupChat).where(GroupChat.active.is_(True)))
        ).scalars().all()

        for group in groups:
            if not bool(getattr(group, "morning_reminder_enabled", False)):
                continue
            hour = (
                group.reminder_hour
                if group.reminder_hour is not None
                else settings.reminder_hour
            )
            if now.hour != hour:
                continue
            if await _already_sent(session, group.chat_id, today, "reminder"):
                continue
            crew = await crew_for_group_chat(session, group)
            if crew is None:
                crew = await ensure_crew_for_group(session, group)
                await session.commit()
            text, kb = await build_morning_text(
                bot, session, today, crew_id=crew.id
            )
            if "нет дня в графике" in text.lower():
                continue
            try:
                await send_with_divert(
                    bot,
                    session,
                    intended_chat_id=group.chat_id,
                    intended_label=group.title or str(group.chat_id),
                    text=text,
                    reply_markup=kb,
                )
                await _mark_sent(session, group.chat_id, today, "reminder")
                # Track for retention morning_open (per member)
                member_ids = (
                    await session.execute(
                        select(CrewMember.user_id).where(CrewMember.crew_id == crew.id)
                    )
                ).scalars().all()
                for uid in member_ids:
                    user = await session.get(User, int(uid))
                    if user and user.onboarding_done:
                        await log_action(user.id, "morning.sent", detail=str(group.chat_id))
            except Exception:
                logger.exception("morning reminder failed chat=%s", group.chat_id)


async def send_missing_nudges(bot: Bot, settings: Settings) -> None:
    """DM athletes who have not finished today's scheduled workout (opt-out via flag)."""
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    from app.db.models import CrewMember, User
    from app.services.crew import crew_for_group_chat, ensure_crew_for_group
    from app.services.history import list_athletes_missing_today
    from app.services.scheduled_tasks import is_cancelled_today
    from app.services.user_actions import log_action

    if await is_cancelled_today("missing_nudge"):
        logger.info("missing nudge skipped — cancelled today")
        return

    tz = ZoneInfo(settings.timezone)
    now = datetime.now(tz)
    today = now.date()
    weekday = today.weekday()

    async with SessionLocal() as session:
        groups = (
            await session.execute(select(GroupChat).where(GroupChat.active.is_(True)))
        ).scalars().all()

        me = await bot.get_me()
        deep_link = f"https://t.me/{me.username}?start=workout"
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=ui.BTN_OPEN_BOT, url=deep_link)]
            ]
        )

        for group in groups:
            if not bool(getattr(group, "missing_nudge_enabled", True)):
                continue
            hour = (
                group.missing_nudge_hour
                if group.missing_nudge_hour is not None
                else settings.missing_nudge_hour
            )
            if now.hour != hour:
                continue
            if await _already_sent(session, group.chat_id, today, "missing_nudge"):
                continue

            crew = await crew_for_group_chat(session, group)
            if crew is None:
                crew = await ensure_crew_for_group(session, group)
                await session.commit()

            from app.services.rotation import (
                MODE_ROTATION,
                crew_mode,
                next_rotation_template,
                reminder_allows,
            )

            if await crew_mode(session, crew.id) == MODE_ROTATION:
                from app.db.models import Crew, SessionStatus, WorkoutSession

                crew_row = await session.get(Crew, crew.id)
                if crew_row is None or not reminder_allows(
                    crew_row.reminder_weekdays, weekday
                ):
                    await _mark_sent(session, group.chat_id, today, "missing_nudge")
                    continue
                member_rows = list(
                    (
                        await session.execute(
                            select(User).where(User.id.in_(
                                select(CrewMember.user_id).where(
                                    CrewMember.crew_id == crew.id
                                )
                            ))
                        )
                    )
                    .scalars()
                    .all()
                )
                sent_any = False
                missing_rot = []
                for user in member_rows:
                    if not user.onboarding_done or not user.telegram_id:
                        continue
                    done = (
                        await session.execute(
                            select(WorkoutSession.id).where(
                                WorkoutSession.user_id == user.id,
                                WorkoutSession.session_date == today,
                                WorkoutSession.status == SessionStatus.finished,
                            )
                        )
                    ).first()
                    if done:
                        continue
                    nxt = await next_rotation_template(
                        session, user_id=user.id, crew_id=crew.id
                    )
                    if nxt is None:
                        continue
                    missing_rot.append((user, nxt))
                for user, nxt in missing_rot:
                    text = (
                        f"{ui.ICO_FIRE} Следующая по ротации: {ui.b(nxt.name)}.\n"
                        f"#{ui.esc(nxt.hashtag)}\n\n"
                        f"Ты ещё не залогировал подходы за сегодня — "
                        f"вечером в сводку попадёшь после лога в личке."
                    )
                    try:
                        await bot.send_message(
                            user.telegram_id, text, reply_markup=kb, parse_mode="HTML"
                        )
                        await log_action(
                            user.id,
                            "nudge.missing",
                            detail=f"{nxt.hashtag}:{today.isoformat()}",
                        )
                        sent_any = True
                    except Exception:
                        logger.exception(
                            "missing nudge DM failed user=%s", user.telegram_id
                        )
                if missing_rot:
                    names = ", ".join(
                        ui.esc(u.display_name or u.short_code) for u, _n in missing_rot[:12]
                    )
                    more = f" +{len(missing_rot) - 12}" if len(missing_rot) > 12 else ""
                    try:
                        await send_with_divert(
                            bot,
                            session,
                            intended_chat_id=group.chat_id,
                            intended_label=group.title or str(group.chat_id),
                            text=f"{ui.ICO_FIRE} Ещё не в сводке (ротация): {names}{more}",
                        )
                        sent_any = True
                    except Exception:
                        logger.exception(
                            "missing nudge group failed chat=%s", group.chat_id
                        )
                if sent_any or not missing_rot:
                    await _mark_sent(session, group.chat_id, today, "missing_nudge")
                continue

            template = await get_template_for_weekday(
                session, weekday, crew_id=crew.id, on_date=today
            )
            if not template:
                await _mark_sent(session, group.chat_id, today, "missing_nudge")
                continue

            missing = await list_athletes_missing_today(
                session, today, template_id=template.id, crew_id=crew.id
            )
            sent_any = False
            for user in missing:
                if not user.telegram_id:
                    continue
                text = (
                    f"{ui.ICO_FIRE} Сегодня {ui.b(template.name)}.\n"
                    f"#{ui.esc(template.hashtag)}\n\n"
                    f"Ты ещё не залогировал подходы за сегодня — "
                    f"вечером в сводку попадёшь после лога в личке."
                )
                try:
                    await bot.send_message(
                        user.telegram_id, text, reply_markup=kb, parse_mode="HTML"
                    )
                    await log_action(
                        user.id,
                        "nudge.missing",
                        detail=f"{template.hashtag}:{today.isoformat()}",
                    )
                    sent_any = True
                except Exception:
                    logger.exception(
                        "missing nudge DM failed user=%s", user.telegram_id
                    )
            # Soft group ping if anyone missing
            if missing:
                names = ", ".join(ui.esc(u.display_name or u.short_code) for u in missing[:12])
                more = f" +{len(missing) - 12}" if len(missing) > 12 else ""
                try:
                    await send_with_divert(
                        bot,
                        session,
                        intended_chat_id=group.chat_id,
                        intended_label=group.title or str(group.chat_id),
                        text=(
                            f"{ui.ICO_FIRE} Ещё не в сводке #{ui.esc(template.hashtag)}: "
                            f"{names}{more}"
                        ),
                    )
                    sent_any = True
                except Exception:
                    logger.exception(
                        "missing nudge group failed chat=%s", group.chat_id
                    )
            if sent_any or not missing:
                await _mark_sent(session, group.chat_id, today, "missing_nudge")
