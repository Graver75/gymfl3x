"""Рассылка запроса согласия на ПДн существующим пользователям без согласия.

Запуск ВНУТРИ контейнера (там BOT_TOKEN и живая БД):
    python -m app.services.pd_broadcast            # dry-run: только счёт и id
    python -m app.services.pd_broadcast --send     # реальная отправка
Опции: --rate 10 (сообщений/сек, максимум 20), --only 123,456 (тест на своих id).
"""

from __future__ import annotations

import argparse
import asyncio

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramForbiddenError, TelegramBadRequest, TelegramRetryAfter
from sqlalchemy import select

from app.config import get_settings
from app.db.models import PdConsent, User
from app.db.session import SessionLocal, init_db
from app.services.pd_consent import CONSENT_TEXT, CONSENT_VERSION, consent_kb

BROADCAST_INTRO = (
    "Привет! Мы обновили правила: по закону о персональных данных (152-ФЗ) "
    "боту нужно твоё явное согласие, чтобы и дальше хранить профиль и тренировки. "
    "Это займёт пару секунд 👇\n\n"
)


async def recipients(only: set[int] | None = None) -> list[int]:
    async with SessionLocal() as session:
        users = (await session.execute(select(User.telegram_id))).scalars().all()
        ok = (
            await session.execute(
                select(PdConsent.telegram_id).where(
                    PdConsent.version == CONSENT_VERSION, PdConsent.revoked_at.is_(None)
                )
            )
        ).scalars().all()
    ok_set = set(ok)
    out = sorted({int(t) for t in users if t and int(t) > 0 and int(t) not in ok_set})
    if only:
        out = [t for t in out if t in only]
    return out


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--send", action="store_true")
    ap.add_argument("--rate", type=float, default=10.0)
    ap.add_argument("--only", default="")
    args = ap.parse_args()
    rate = max(0.5, min(args.rate, 20.0))
    only = {int(x) for x in args.only.split(",") if x.strip()} or None

    await init_db()  # idempotent; creates pd_consents if missing
    ids = await recipients(only)
    print(f"recipients: {len(ids)}")
    print(ids)
    if not args.send:
        print("DRY-RUN: nothing sent. Add --send to deliver.")
        return

    bot = Bot(get_settings().bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    sent = blocked = failed = 0
    try:
        for tid in ids:
            while True:
                try:
                    await bot.send_message(tid, BROADCAST_INTRO + CONSENT_TEXT, reply_markup=consent_kb())
                    sent += 1
                    break
                except TelegramRetryAfter as e:
                    await asyncio.sleep(e.retry_after + 1)
                except TelegramForbiddenError:
                    blocked += 1
                    break
                except TelegramBadRequest as e:
                    failed += 1
                    print("bad request", tid, e)
                    break
            await asyncio.sleep(1.0 / rate)
    finally:
        await bot.session.close()
    print(f"sent={sent} blocked={blocked} failed={failed}")


if __name__ == "__main__":
    asyncio.run(main())
