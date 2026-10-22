"""Helpers for Telegram API calls that often fail harmlessly."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from aiogram import Bot
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

logger = logging.getLogger("gymflex.tg")

_BENIGN_BAD_REQUEST = (
    "query is too old",
    "query id is invalid",
    "message is not modified",
    "message to edit not found",
    "message can't be edited",
    "button_data_invalid",
)

# Telegram shows typing ~5s; refresh a bit sooner.
_TYPING_REFRESH_SEC = 4.0


def is_benign_telegram_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    if isinstance(exc, TelegramNetworkError):
        return True
    if isinstance(exc, TelegramBadRequest):
        return any(s in text for s in _BENIGN_BAD_REQUEST)
    return False


@asynccontextmanager
async def typing_indicator(bot: Bot, chat_id: int) -> AsyncIterator[None]:
    """Keep «бот печатает…» visible until the block exits (LLM wait)."""

    async def _loop() -> None:
        while True:
            try:
                await bot.send_chat_action(chat_id, ChatAction.TYPING)
            except Exception as exc:
                if not is_benign_telegram_error(exc):
                    logger.debug("send_chat_action typing failed: %s", exc)
            try:
                await asyncio.sleep(_TYPING_REFRESH_SEC)
            except asyncio.CancelledError:
                raise

    task = asyncio.create_task(_loop(), name=f"typing:{chat_id}")
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass


def chunk_telegram_text(text: str, limit: int = 3500) -> list[str]:
    """Split long Telegram HTML/text on newlines; never mid-word hard-cut.

    Prefers splitting between ``</blockquote>`` cards so HTML tags stay balanced
    (Telegram rejects messages with an unclosed ``<blockquote>``).
    """
    text = (text or "").rstrip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    # Prefer card boundaries first
    if "</blockquote>" in text:
        parts = re.split(r"(?<=</blockquote>)\n*", text)
        chunks: list[str] = []
        buf = ""
        for part in parts:
            if not part:
                continue
            candidate = f"{buf}\n\n{part}".strip() if buf else part
            if buf and len(candidate) > limit:
                chunks.append(buf.strip())
                buf = part
            else:
                buf = candidate
        if buf:
            if len(buf) <= limit:
                chunks.append(buf.strip())
            else:
                chunks.extend(_chunk_by_lines(buf, limit))
        return [c for c in chunks if c]

    return _chunk_by_lines(text, limit)


def _chunk_by_lines(text: str, limit: int) -> list[str]:
    chunks: list[str] = []
    buf: list[str] = []
    size = 0
    for line in text.split("\n"):
        while len(line) > limit:
            if buf:
                chunks.append("\n".join(buf))
                buf = []
                size = 0
            chunks.append(line[:limit])
            line = line[limit:]
        add = len(line) + (1 if buf else 0)
        if buf and size + add > limit:
            chunks.append("\n".join(buf))
            buf = [line]
            size = len(line)
        else:
            buf.append(line)
            size += add
    if buf:
        chunks.append("\n".join(buf))
    return chunks


async def safe_callback_answer(
    callback: CallbackQuery,
    text: str | None = None,
    *,
    show_alert: bool = False,
) -> None:
    try:
        await callback.answer(text, show_alert=show_alert)
    except Exception as exc:
        if is_benign_telegram_error(exc):
            logger.debug("callback.answer skipped: %s", exc)
            return
        logger.warning("callback.answer failed: %s", exc)


async def safe_edit_text(
    message: Message,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
    **kwargs: Any,
) -> bool:
    """edit_text; ignore 'message is not modified'. Returns False if skipped/failed benignly."""
    try:
        await message.edit_text(text, reply_markup=reply_markup, **kwargs)
        return True
    except TelegramBadRequest as exc:
        low = str(exc).lower()
        if "message is not modified" in low:
            return False
        if "can't parse entities" in low or "can't find end tag" in low:
            # Broken HTML — retry without parse_mode so the button still updates.
            try:
                await message.edit_text(
                    text, reply_markup=reply_markup, parse_mode=None, **kwargs
                )
                return True
            except Exception:
                logger.warning("edit_text HTML parse failed: %s", exc)
                return False
        if is_benign_telegram_error(exc):
            logger.debug("edit_text skipped: %s", exc)
            return False
        raise
