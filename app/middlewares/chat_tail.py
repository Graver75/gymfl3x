"""Capture recent private-chat bubbles for spontaneous coach context."""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.client.session.middlewares.base import NextRequestMiddlewareType
from aiogram.enums import ChatType
from aiogram.methods import EditMessageText, SendMessage, TelegramMethod
from aiogram.methods.base import TelegramType
from aiogram.types import Message, TelegramObject

from app.db.session import SessionLocal
from app.services.chat_tail import append_chat_tail, update_chat_tail_message

logger = logging.getLogger("gymflex.chat_tail")


def _is_private_chat_id(chat_id: int | str | None) -> bool:
    if chat_id is None:
        return False
    try:
        return int(chat_id) > 0
    except (TypeError, ValueError):
        return False


class ChatTailInboundMiddleware(BaseMiddleware):
    """After handlers: store user private text (current msg not yet in DB during coach)."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        result = await handler(event, data)
        if not isinstance(event, Message):
            return result
        if event.chat.type != ChatType.PRIVATE:
            return result
        if event.from_user is None:
            return result
        text = (event.text or event.caption or "").strip()
        if not text:
            return result
        try:
            async with SessionLocal() as session:
                await append_chat_tail(
                    session,
                    event.from_user.id,
                    role="user",
                    content=text,
                    tg_message_id=event.message_id,
                )
                await session.commit()
        except Exception:
            logger.debug("chat_tail inbound save failed", exc_info=True)
        return result


class ChatTailOutboundMiddleware(BaseRequestMiddleware):
    """Record bot SendMessage / update on EditMessageText in private chats."""

    async def __call__(
        self,
        make_request: NextRequestMiddlewareType[TelegramType],
        bot: Any,
        method: TelegramMethod[TelegramType],
    ) -> Any:
        result = await make_request(bot, method)
        try:
            await self._record(method, result)
        except Exception:
            logger.debug("chat_tail outbound save failed", exc_info=True)
        return result

    async def _record(self, method: TelegramMethod[Any], result: Any) -> None:
        if isinstance(method, SendMessage):
            if not _is_private_chat_id(method.chat_id):
                return
            text = method.text or ""
            tg_message_id = getattr(result, "message_id", None)
            async with SessionLocal() as session:
                await append_chat_tail(
                    session,
                    int(method.chat_id),
                    role="bot",
                    content=text,
                    tg_message_id=int(tg_message_id) if tg_message_id is not None else None,
                )
                await session.commit()
            return

        if isinstance(method, EditMessageText):
            chat_id = method.chat_id
            if chat_id is None or not _is_private_chat_id(chat_id):
                return
            msg_id = method.message_id
            if msg_id is None and result is not None:
                msg_id = getattr(result, "message_id", None)
            if msg_id is None:
                return
            async with SessionLocal() as session:
                await update_chat_tail_message(
                    session,
                    int(chat_id),
                    tg_message_id=int(msg_id),
                    content=method.text or "",
                )
                await session.commit()
