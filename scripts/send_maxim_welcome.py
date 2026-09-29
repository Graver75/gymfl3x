#!/usr/bin/env python3
"""One-shot welcome DM to Maxim. Safe to re-run: marker file prevents duplicates."""
from __future__ import annotations

import asyncio
import logging
from datetime import date
from pathlib import Path

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("maxim_welcome")

TARGET_DATE = date(2026, 9, 29)
MARKER = Path("/root/gymfl3x/data/maxim_welcome_sent.flag")
TEXT_PATH = Path("/root/gymfl3x/scripts/maxim_welcome.html")
TELEGRAM_ID = 713983986


async def main() -> None:
    today = date.today()
    if today != TARGET_DATE:
        log.info("skip: today=%s target=%s", today, TARGET_DATE)
        return
    if MARKER.exists():
        log.info("skip: already sent (%s)", MARKER.read_text(encoding="utf-8")[:200])
        return
    text = TEXT_PATH.read_text(encoding="utf-8")

    import sys
    sys.path.insert(0, "/root/gymfl3x")
    from aiogram import Bot
    from aiogram.client.default import DefaultBotProperties
    from aiogram.enums import ParseMode
    from app.config import get_settings

    settings = get_settings()
    bot = Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    try:
        msg = await bot.send_message(TELEGRAM_ID, text)
        MARKER.parent.mkdir(parents=True, exist_ok=True)
        MARKER.write_text(
            f"sent message_id={msg.message_id} date={today.isoformat()}\n",
            encoding="utf-8",
        )
        log.info("sent_ok message_id=%s", msg.message_id)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
