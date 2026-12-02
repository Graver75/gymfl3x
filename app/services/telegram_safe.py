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


# Bot API rejects text longer than this (the string we send, tags included).
TELEGRAM_MESSAGE_LIMIT = 4096

_TAG_RE = re.compile(r"<(/?)([a-zA-Z][\w-]*)([^>]*)>")
_ATOMIC_TAGS = frozenset({"pre", "code", "blockquote"})


def chunk_telegram_text(text: str, limit: int = 3500) -> list[str]:
    """Split Telegram HTML/text so each piece is under ``limit`` (hard cap 4096).

    Does not cut through a tag, and does not cut through a ``<pre>``, ``<code>``
    or ``<blockquote>`` that fits in one message (a markdown table is a
    ``<pre>``). When a split falls inside an open span, that span is closed at
    the end of the chunk and reopened on the next one.
    """
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").rstrip()
    if not text:
        return []
    limit = max(1, min(int(limit), TELEGRAM_MESSAGE_LIMIT))
    if len(text) <= limit:
        return [text]
    try:
        parts = _split_balanced(text, limit)
    except Exception:
        logger.exception("chunk_telegram_text failed; line fallback")
        parts = []
    if not parts:
        parts = _chunk_by_lines(text, limit)
    return [p for p in parts if p and p.strip()]


def _split_balanced(text: str, limit: int) -> list[str]:
    tags = list(_TAG_RE.finditer(text))
    tag_ranges = [(m.start(), m.end()) for m in tags]
    spans = _atomic_spans(tags)
    n = len(text)
    chunks: list[str] = []
    pos = 0
    guard = 0
    while pos < n:
        guard += 1
        if guard > n + 2:
            chunks.append(_balance(text, tags, pos, min(n, pos + limit)).rstrip())
            break
        if not text[pos:].strip():
            break
        end = _choose_end(text, tags, tag_ranges, spans, pos, limit)
        if end <= pos:
            end = min(n, pos + 1)
        piece = _balance(text, tags, pos, end)
        if piece.strip():
            chunks.append(piece.rstrip())
        pos = end if end > pos else pos + 1
    return chunks


def _atomic_spans(tags: list[re.Match[str]]) -> list[tuple[int, int]]:
    stack: list[tuple[str, int]] = []
    spans: list[tuple[int, int]] = []
    for match in tags:
        name = match.group(2).lower()
        if name not in _ATOMIC_TAGS:
            continue
        raw = match.group(0)
        if raw.endswith("/>"):
            continue
        if match.group(1):
            for i in range(len(stack) - 1, -1, -1):
                if stack[i][0] == name:
                    spans.append((stack[i][1], match.end()))
                    del stack[i:]
                    break
        else:
            stack.append((name, match.start()))
    return spans


def _stack_at(tags: list[re.Match[str]], pos: int) -> list[tuple[str, str]]:
    stack: list[tuple[str, str]] = []
    for match in tags:
        if match.start() >= pos:
            break
        name = match.group(2).lower()
        raw = match.group(0)
        if raw.endswith("/>") or name == "br":
            continue
        if match.group(1):
            for i in range(len(stack) - 1, -1, -1):
                if stack[i][0] == name:
                    stack.pop(i)
                    break
        else:
            stack.append((name, raw))
    return stack


def _balance(text: str, tags: list[re.Match[str]], start: int, end: int) -> str:
    if end < start:
        end = start
    opened = _stack_at(tags, start)
    still = _stack_at(tags, end)
    prefix = "".join(raw for _, raw in opened)
    suffix = "".join(f"</{name}>" for name, _ in reversed(still))
    return prefix + text[start:end] + suffix


def _inside_tag(pos: int, tag_ranges: list[tuple[int, int]]) -> tuple[int, int] | None:
    for start, end in tag_ranges:
        if start < pos < end:
            return (start, end)
        if start >= pos:
            break
    return None


def _fits(
    text: str,
    tags: list[re.Match[str]],
    start: int,
    end: int,
    limit: int,
    tag_ranges: list[tuple[int, int]],
) -> bool:
    if end <= start or end > len(text):
        return False
    if _inside_tag(end, tag_ranges):
        return False
    return len(_balance(text, tags, start, end)) <= limit


def _choose_end(
    text: str,
    tags: list[re.Match[str]],
    tag_ranges: list[tuple[int, int]],
    spans: list[tuple[int, int]],
    pos: int,
    limit: int,
) -> int:
    n = len(text)
    hi = min(n, pos + limit)
    best = pos
    lo = pos + 1
    while lo <= hi:
        mid = (lo + hi) // 2
        snapped = _snap_out_of_tag(pos, mid, tag_ranges)
        if snapped <= pos:
            lo = mid + 1
            continue
        if _fits(text, tags, pos, snapped, limit, tag_ranges):
            best = snapped
            lo = mid + 1
        else:
            hi = mid - 1
    if best <= pos:
        # A single tag longer than the limit, or a prefix of reopen tags.
        nxt = _snap_out_of_tag(pos, min(n, pos + 1), tag_ranges)
        return nxt if nxt > pos else min(n, pos + 1)

    end = _respect_atomic(text, tags, tag_ranges, spans, pos, best, limit)
    if not _fits(text, tags, pos, end, limit, tag_ranges):
        end = best
    end = _nice_boundary(text, tag_ranges, spans, pos, end)
    if not _fits(text, tags, pos, end, limit, tag_ranges):
        end = best if _fits(text, tags, pos, best, limit, tag_ranges) else end
    return end if end > pos else min(n, pos + 1)


def _snap_out_of_tag(
    pos: int, end: int, tag_ranges: list[tuple[int, int]]
) -> int:
    hit = _inside_tag(end, tag_ranges)
    if not hit:
        return end
    start, stop = hit
    if start > pos:
        return start
    return stop if stop > pos else end


def _span_holding(spans: list[tuple[int, int]], point: int) -> tuple[int, int] | None:
    holder: tuple[int, int] | None = None
    for start, end in spans:
        if start < point < end and (holder is None or start >= holder[0]):
            holder = (start, end)
    return holder


def _respect_atomic(
    text: str,
    tags: list[re.Match[str]],
    tag_ranges: list[tuple[int, int]],
    spans: list[tuple[int, int]],
    pos: int,
    fit: int,
    limit: int,
) -> int:
    """Keep a table / pre / card whole when it fits; otherwise cut before it."""
    seen = 0
    while seen < 6:
        seen += 1
        holder = _span_holding(spans, fit)
        if holder is None:
            return fit
        start, end = holder
        span_len = end - start
        if start <= pos:
            if span_len <= limit and _fits(text, tags, pos, end, limit, tag_ranges):
                return end
            return fit
        if span_len <= limit and _fits(text, tags, pos, end, limit, tag_ranges):
            fit = end
            continue
        # Next message starts at the block so we don't slice it in half.
        return start
    return fit


def _nice_boundary(
    text: str,
    tag_ranges: list[tuple[int, int]],
    spans: list[tuple[int, int]],
    pos: int,
    fit: int,
) -> int:
    window = text[pos:fit]
    for sep in ("\n\n", "\n", " "):
        idx = window.rfind(sep)
        while idx != -1:
            end = pos + idx + len(sep)
            if end <= pos or end > fit:
                break
            if _inside_tag(end, tag_ranges):
                idx = window.rfind(sep, 0, idx)
                continue
            if _span_holding(spans, end) and not _span_holding(spans, fit):
                return fit
            return end
    return fit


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
