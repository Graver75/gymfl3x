"""Live-edit the admin «Скрытые ИИ» status message while a job runs."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from aiogram import Bot

from app.db.session import SessionLocal
from app.keyboards import admin_hidden_kb
from app.services.telegram_safe import is_benign_telegram_error, safe_edit_text

logger = logging.getLogger("gymflex.hidden_live")

_POLL_SEC = 2.5
_WAIT_START_SEC = 8.0
_watch_task: asyncio.Task | None = None
_watch_key: tuple[int, int] | None = None  # chat_id, message_id
_last_text: str | None = None


async def _merged_history() -> list[dict[str, Any]]:
    from app.services.program_review import load_run_history as load_pr_history
    from app.services.week_plan import load_run_history

    async with SessionLocal() as session:
        hist_wp = await load_run_history(session)
        hist_pr = await load_pr_history(session)
    return sorted(
        [{**h, "job": h.get("job") or "week_plan"} for h in hist_wp]
        + [{**h, "job": h.get("job") or "program_review"} for h in hist_pr],
        key=lambda x: str(x.get("at") or ""),
        reverse=True,
    )


async def _render_status() -> tuple[str, bool]:
    from app.services.program_review import any_hidden_job_running
    from app.services.week_plan import format_hidden_status_html

    running = any_hidden_job_running()
    text = format_hidden_status_html(history=await _merged_history())
    return text, running


async def _push(bot: Bot, chat_id: int, message_id: int, *, force: bool = False) -> bool:
    """Edit status message. Returns whether a job is still running."""
    global _last_text

    text, running = await _render_status()
    if not force and text == _last_text:
        return running
    try:
        await bot.edit_message_text(
            text,
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=admin_hidden_kb(running=running),
        )
        _last_text = text
    except Exception as exc:
        if is_benign_telegram_error(exc):
            _last_text = text
        else:
            logger.debug("hidden status live edit failed: %s", exc)
    return running


async def _loop(
    bot: Bot,
    chat_id: int,
    message_id: int,
    *,
    wait_start: bool,
) -> None:
    global _watch_task, _watch_key
    from app.services.program_review import any_hidden_job_running

    try:
        if wait_start and not any_hidden_job_running():
            deadline = asyncio.get_running_loop().time() + _WAIT_START_SEC
            while not any_hidden_job_running():
                if asyncio.get_running_loop().time() >= deadline:
                    return
                await asyncio.sleep(0.2)

        while True:
            running = await _push(bot, chat_id, message_id)
            if not running:
                await asyncio.sleep(0.4)
                await _push(bot, chat_id, message_id, force=True)
                return
            await asyncio.sleep(_POLL_SEC)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("hidden status live watcher crashed")
    finally:
        if _watch_key == (chat_id, message_id):
            _watch_task = None
            _watch_key = None


def stop_hidden_status_live() -> None:
    """Cancel the live watcher (e.g. left the screen / final result)."""
    global _watch_task, _watch_key, _last_text
    task = _watch_task
    _watch_task = None
    _watch_key = None
    _last_text = None
    if task is not None and not task.done():
        task.cancel()


def start_hidden_status_live(
    bot: Bot,
    chat_id: int,
    message_id: int,
    *,
    wait_start: bool = False,
) -> None:
    """Keep editing this message while any hidden AI job is running."""
    global _watch_task, _watch_key, _last_text
    from app.services.program_review import any_hidden_job_running

    if not wait_start and not any_hidden_job_running():
        return
    key = (chat_id, message_id)
    if _watch_task is not None and not _watch_task.done() and _watch_key == key:
        return
    stop_hidden_status_live()
    _watch_key = key
    _last_text = None
    _watch_task = asyncio.create_task(
        _loop(bot, chat_id, message_id, wait_start=wait_start),
        name=f"hidden-live:{chat_id}:{message_id}",
    )


async def paint_hidden_status(message, *, start_live: bool = True) -> None:
    """Edit message to current status HTML; optionally start live watcher."""
    from app.services.program_review import any_hidden_job_running

    text, running = await _render_status()
    await safe_edit_text(
        message,
        text,
        reply_markup=admin_hidden_kb(running=running),
    )
    if start_live and running and message.chat is not None:
        start_hidden_status_live(message.bot, message.chat.id, message.message_id)
