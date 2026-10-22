"""Guard: в личке без согласия на обработку ПДн ни один хендлер не запускается.

Регистрируется ПЕРВЫМ outer-middleware, чтобы до согласия не отрабатывали
get_or_create_user, CrewAutoSync и т.п. (т.е. ничего не пишется в БД).
Группы не трогаем — там бот не задаёт вопросов, см. отчёт/README.
"""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject

from app.services.pd_consent import CONSENT_TEXT, consent_kb, has_consent

logger = logging.getLogger("gymflex.pd_consent")

_ALLOWED_COMMANDS = ("/privacy",)


class PdConsentMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        if user is None or user.is_bot:
            return await handler(event, data)

        if isinstance(event, Message):
            if event.chat.type != "private":
                return await handler(event, data)
            text = (event.text or "").strip()
            if text.split("@")[0].split(" ")[0] in _ALLOWED_COMMANDS:
                return await handler(event, data)
        elif isinstance(event, CallbackQuery):
            msg = event.message
            chat_type = getattr(getattr(msg, "chat", None), "type", "private")
            if chat_type != "private":
                return await handler(event, data)
            if (event.data or "").startswith("pd:"):
                return await handler(event, data)
        else:
            return await handler(event, data)

        try:
            if await has_consent(user.id):
                return await handler(event, data)
        except Exception:
            # Таблицы ещё нет / БД недоступна — не роняем бота, но и не пускаем дальше.
            logger.exception("pd consent check failed")

        try:
            if isinstance(event, CallbackQuery):
                await event.answer("Сначала нужно согласие на обработку данных", show_alert=False)
                if event.message is not None:
                    await event.message.answer(CONSENT_TEXT, reply_markup=consent_kb())
            else:
                await event.answer(CONSENT_TEXT, reply_markup=consent_kb())
        except Exception:
            logger.exception("pd consent prompt failed")
        return None
