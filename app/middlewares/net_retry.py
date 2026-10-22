"""Retry Telegram calls on flaky VPS ↔ api.telegram.org links (evening resets/timeouts)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from aiogram.client.session.middlewares.base import (
    BaseRequestMiddleware,
    NextRequestMiddlewareType,
)
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import TelegramMethod
from aiogram.methods.base import TelegramType

logger = logging.getLogger("gymflex.net")

# Safe to repeat: a duplicate edit/answer only yields a benign «not modified» / «too old».
_IDEMPOTENT = {
    "editMessageText",
    "editMessageReplyMarkup",
    "editMessageCaption",
    "answerCallbackQuery",
    "deleteMessage",
    "sendChatAction",
}
# May duplicate if the first attempt reached Telegram — retry only when it surely did not.
_SEND = {"sendMessage"}
_QUICK_TIMEOUT_S = 10.0
_DELAYS_S = (0.5, 1.5)


def _surely_not_sent(exc: BaseException) -> bool:
    return "cannot connect" in str(exc).lower()


class NetRetryMiddleware(BaseRequestMiddleware):
    async def __call__(
        self,
        make_request: NextRequestMiddlewareType[TelegramType],
        bot: Any,
        method: TelegramMethod[TelegramType],
    ) -> Any:
        name = getattr(method, "__api_method__", "")
        if name not in _IDEMPOTENT and name not in _SEND:
            return await make_request(bot, method)
        quick = name in _IDEMPOTENT
        for attempt in range(len(_DELAYS_S) + 1):
            try:
                if quick:
                    return await asyncio.wait_for(
                        make_request(bot, method), _QUICK_TIMEOUT_S
                    )
                return await make_request(bot, method)
            except (TelegramNetworkError, asyncio.TimeoutError) as exc:
                can_retry = quick or _surely_not_sent(exc)
                if not can_retry or attempt >= len(_DELAYS_S):
                    if isinstance(exc, asyncio.TimeoutError):
                        raise TelegramNetworkError(
                            method=method, message="Request timeout error"
                        ) from exc
                    raise
                logger.info(
                    "tg %s retry %s after %s", name, attempt + 1, str(exc)[:80] or "timeout"
                )
                await asyncio.sleep(_DELAYS_S[attempt])
        raise RuntimeError("unreachable")
