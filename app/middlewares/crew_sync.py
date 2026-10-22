"""Recount the user's group chats when they talk to the bot; grant chat programs."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot
from aiogram.enums import ChatType
from aiogram.types import TelegramObject

from app import ui_copy as ui

logger = logging.getLogger("gymflex.crew_sync")

SYNC_EVERY_SEC = 600
_last_sync: dict[int, float] = {}
_running: set[int] = set()


async def _sync_and_notify(bot: Bot, telegram_id: int) -> None:
    from sqlalchemy import select

    from app.db.models import User
    from app.db.session import SessionLocal
    from app.services.crew import sync_user_crews

    async with SessionLocal() as session:
        user = (
            await session.execute(select(User).where(User.telegram_id == telegram_id))
        ).scalar_one_or_none()
        if user is None or not user.onboarding_done:
            return
        added, active_changed = await sync_user_crews(session, bot, user)
        await session.commit()
        active_id = user.active_crew_id
        names = [(c.id, c.name) for c in added]
    if not names:
        return
    active_name = next((n for cid, n in names if cid == active_id), None)
    lines = []
    if active_changed and active_name:
        lines.append(f"{ui.ICO_GROUP_PROGRAM} Твоя программа теперь {ui.b(active_name)} — из твоего чата.")
    others = [n for cid, n in names if not (active_changed and cid == active_id)]
    if others:
        listed = ", ".join(ui.b(n) for n in others)
        word = "Добавлена программа" if len(others) == 1 else "Добавлены программы"
        lines.append(f"{ui.ICO_GROUP_PROGRAM} {word}: {listed}.")
        lines.append(
            f"Сменить активную — «{ui.BTN_PROGRAM}» → «{ui.BTN_PROGRAM_PICK}»."
        )
    else:
        lines.append(f"Дни и упражнения — в «{ui.BTN_PROGRAM}».")
    await bot.send_message(telegram_id, "\n".join(lines))


async def _run(bot: Bot, telegram_id: int) -> None:
    try:
        await _sync_and_notify(bot, telegram_id)
    except Exception:
        logger.exception("crew auto-sync failed tg=%s", telegram_id)
    finally:
        _running.discard(telegram_id)


def schedule_crew_sync(bot: Bot, telegram_id: int, *, force: bool = False) -> None:
    """Background chat recount for one user, at most once per SYNC_EVERY_SEC."""
    now = time.monotonic()
    if telegram_id in _running:
        return
    if not force and now - _last_sync.get(telegram_id, -SYNC_EVERY_SEC) < SYNC_EVERY_SEC:
        return
    _last_sync[telegram_id] = now
    _running.add(telegram_id)
    asyncio.create_task(_run(bot, telegram_id))


class CrewAutoSyncMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        result = await handler(event, data)
        chat = data.get("event_chat")
        user = data.get("event_from_user")
        bot = data.get("bot")
        if chat is not None and chat.type == ChatType.PRIVATE and user and bot:
            schedule_crew_sync(bot, user.id)
        return result
