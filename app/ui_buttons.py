"""Telegram button styles (Bot API): success / danger / primary."""

from __future__ import annotations

from typing import Literal

from aiogram.types import InlineKeyboardButton

Style = Literal["success", "danger", "primary"]

STYLE_SUCCESS: Style = "success"
STYLE_DANGER: Style = "danger"
STYLE_PRIMARY: Style = "primary"


def btn(
    text: str,
    callback_data: str,
    *,
    style: Style | None = None,
    url: str | None = None,
    **kwargs,
) -> InlineKeyboardButton:
    """Inline button with optional Telegram color style."""
    kw: dict = {"text": text, **kwargs}
    if url is not None:
        kw["url"] = url
    else:
        kw["callback_data"] = callback_data
    if style is not None:
        kw["style"] = style
    return InlineKeyboardButton(**kw)


def ok(text: str, callback_data: str, **kwargs) -> InlineKeyboardButton:
    return btn(text, callback_data, style=STYLE_SUCCESS, **kwargs)


def bad(text: str, callback_data: str, **kwargs) -> InlineKeyboardButton:
    return btn(text, callback_data, style=STYLE_DANGER, **kwargs)


def cta(text: str, callback_data: str, **kwargs) -> InlineKeyboardButton:
    return btn(text, callback_data, style=STYLE_PRIMARY, **kwargs)


def ai(text: str, callback_data: str, **kwargs) -> InlineKeyboardButton:
    """Blue primary — all coach / NN interaction buttons."""
    return cta(text, callback_data, **kwargs)
