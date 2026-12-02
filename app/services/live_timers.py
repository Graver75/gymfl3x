"""One in-process ticker per athlete for hold and rest clocks.

Edits the same Telegram message every few seconds. No scheduler jobs:
a handful of ``asyncio`` tasks is enough for a 1-core box, and each task
dies on cancel, navigation, or process restart.

The tick only refreshes the text. Elapsed time is computed from a unix
timestamp kept in FSM, so «Стоп» still records the real hold after a
restart even though the ticker itself is gone.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

TICK_SEC = 5.0
DEFAULT_REST_SEC = 90
REST_STEP_SEC = 15
REST_MIN_SEC = 0
REST_MAX_SEC = 300

Render = Callable[[], Awaitable[tuple[str, Any]]]
StopWhen = Callable[[], bool]
OnDone = Callable[[], Awaitable[None]]


def clamp_rest(total: int) -> int:
    return max(REST_MIN_SEC, min(REST_MAX_SEC, int(total)))


def elapsed_seconds(started_at: float, now: float | None = None) -> int:
    current = time.time() if now is None else now
    return max(0, int(current - float(started_at)))


def remaining_seconds(started_at: float, total: int, now: float | None = None) -> int:
    return max(0, int(total) - elapsed_seconds(started_at, now))


def rest_clock_anchor(box: dict | None, now: float | None = None) -> tuple[float, int] | None:
    """Started timestamp and total of a running rest ticker.

    Rebuilding the after-set screen (leaving a superset, for example)
    reuses this anchor so the countdown does not jump back to full.
    """
    if not box or box.get("kind") != "rest":
        return None
    try:
        started = float(box["started"])
        total = int(box["total"])
    except (KeyError, TypeError, ValueError):
        return None
    if total <= 0 or remaining_seconds(started, total, now) <= 0:
        return None
    return started, total


@dataclass
class _Live:
    task: asyncio.Task
    kind: str
    chat_id: int
    user_id: int
    message_id: int
    box: dict
    generation: int
    last_text: str = ""
    finished: bool = False


_registry: dict[tuple[int, int], _Live] = {}
_generation = 0


def _key(chat_id: int, user_id: int) -> tuple[int, int]:
    return (int(chat_id), int(user_id))


def active_kind(chat_id: int, user_id: int) -> str | None:
    live = _registry.get(_key(chat_id, user_id))
    if live is None or live.finished:
        return None
    return live.kind


def live_box(chat_id: int, user_id: int) -> dict | None:
    live = _registry.get(_key(chat_id, user_id))
    if live is None or live.finished:
        return None
    return live.box


async def cancel(chat_id: int, user_id: int) -> None:
    """Stop the ticker for this athlete. Safe to call from inside the task."""
    live = _registry.pop(_key(chat_id, user_id), None)
    if live is None:
        return
    live.finished = True
    current = asyncio.current_task()
    if live.task is current or live.task.done():
        return
    live.task.cancel()
    try:
        await live.task
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.debug("timer cancel", exc_info=True)


async def cancel_all() -> None:
    keys = list(_registry)
    for chat_id, user_id in keys:
        await cancel(chat_id, user_id)


async def start_ticker(
    bot,
    *,
    chat_id: int,
    user_id: int,
    message_id: int,
    kind: str,
    box: dict,
    render: Render,
    stop_when: StopWhen | None = None,
    on_done: OnDone | None = None,
    interval: float = TICK_SEC,
) -> None:
    """Replace any previous ticker for this athlete and start a new one."""
    await cancel(chat_id, user_id)
    global _generation
    _generation += 1
    gen = _generation
    key = _key(chat_id, user_id)

    async def _loop() -> None:
        try:
            while True:
                await asyncio.sleep(interval)
                live = _registry.get(key)
                if live is None or live.generation != gen or live.finished:
                    return
                if stop_when is not None and stop_when():
                    live.finished = True
                    _registry.pop(key, None)
                    if on_done is not None:
                        try:
                            await on_done()
                        except Exception:
                            logger.exception("timer on_done failed")
                    return
                try:
                    text, markup = await render()
                except Exception:
                    logger.exception("timer render failed")
                    _registry.pop(key, None)
                    return
                if text == live.last_text:
                    continue
                try:
                    await bot.edit_message_text(
                        text,
                        chat_id=chat_id,
                        message_id=message_id,
                        reply_markup=markup,
                    )
                    live.last_text = text
                except Exception as exc:
                    if _is_not_modified(exc):
                        live.last_text = text
                        continue
                    retry = _retry_after(exc)
                    if retry is not None:
                        await asyncio.sleep(retry)
                        continue
                    logger.info("timer edit stopped: %s", exc)
                    _registry.pop(key, None)
                    return
        except asyncio.CancelledError:
            return

    task = asyncio.create_task(_loop(), name=f"live-{kind}-{chat_id}-{user_id}")
    _registry[key] = _Live(
        task=task,
        kind=kind,
        chat_id=int(chat_id),
        user_id=int(user_id),
        message_id=int(message_id),
        box=box,
        generation=gen,
    )


def _is_not_modified(exc: Exception) -> bool:
    text = str(exc).lower()
    return "not modified" in text


def _retry_after(exc: Exception) -> float | None:
    retry = getattr(exc, "retry_after", None)
    if retry is None:
        return None
    try:
        return float(retry) + 0.5
    except (TypeError, ValueError):
        return None
