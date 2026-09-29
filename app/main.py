from __future__ import annotations

import asyncio
import logging
import sys

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.config import get_settings
from app.db.session import SessionLocal, init_db
from app.fsm_storage import SQLiteStorage, sqlite_path_from_database_url
from app.handlers import setup_routers
from app.logging_setup import setup_logging
from app.middlewares import (
    ChatTailInboundMiddleware,
    ChatTailOutboundMiddleware,
    ClearStateOnMenuMiddleware,
    EnsureCallbackAnsweredMiddleware,
)
from app.services.archive import backfill_archive
from app.services.reminders import (
    send_evening_recaps,
    send_missing_nudges,
    send_morning_reminders,
)
from app.services.ai_digests import send_week_digests
from app.services.backup import send_scheduled_backup
from app.services.strength_levels import (
    ensure_standards,
    reseed_standards,
    sync_standards_from_catalog,
)

logger = logging.getLogger("gymflex")


def _build_fsm_storage(settings) -> MemoryStorage | SQLiteStorage:
    try:
        db_path = sqlite_path_from_database_url(settings.database_url)
        # Separate file so workout FSM writes do not contend with the main DB.
        fsm_path = db_path.with_name(f"{db_path.stem}_fsm{db_path.suffix or '.db'}")
        return SQLiteStorage(fsm_path)
    except Exception:
        logger.exception("FSM SQLite storage failed; falling back to MemoryStorage")
        return MemoryStorage()


async def main() -> None:
    settings = get_settings()
    setup_logging(settings)
    await init_db()
    async with SessionLocal() as session:
        added = await backfill_archive(session)
        if added:
            logger.info("Exercise archive backfill: +%s", added)
        seeded = await ensure_standards(session)
        if seeded:
            logger.info("Strength standards seed: +%s", seeded)
        reseeded = await reseed_standards(session)
        if reseeded:
            logger.info("Strength standards reseed: %s rows", reseeded)
        synced = await sync_standards_from_catalog(session)
        if synced:
            logger.info("Strength standards catalog sync: +%s", synced)
        from app.services.coach_prompts import ensure_prompt_seeds

        await ensure_prompt_seeds(session)
        from app.services.llm_providers import reload_tokenn_api_key_cache

        await reload_tokenn_api_key_cache(session)
        from app.services.archive import sync_machines_from_archive

        synced_m = await sync_machines_from_archive(session)
        if synced_m:
            logger.info("Machine names reconciled across templates: %s rows", synced_m)
        from app.services.exercise_state import scrub_skipped_session_orphans

        scrubbed = await scrub_skipped_session_orphans(session)
        if scrubbed["sessions"] or scrubbed["notes"]:
            logger.info(
                "Scrubbed skipped session orphans: sessions=%s notes=%s",
                scrubbed["sessions"],
                scrubbed["notes"],
            )
        from app.services.session_time_migrate import migrate_session_finished_at_to_utc

        migrated = await migrate_session_finished_at_to_utc(session)
        if migrated:
            logger.info("Session finished_at → UTC migration: %s rows", migrated)
        from app.services.forearm_superset_migrate import migrate_forearm_superset_split

        forearm_n = await migrate_forearm_superset_split(session)
        if forearm_n:
            logger.info("Forearm superset split migration: ~%s set rows", forearm_n)
        from app.services.forearm_superset_migrate import seed_forearm_pair_keys

        pair_n = await seed_forearm_pair_keys(session)
        if pair_n:
            logger.info("Forearm pair key seed: ~%s rows", pair_n)
        from app.services.bodyweight_migrate import seed_bodyweight_flags

        bw_n = await seed_bodyweight_flags(session)
        if bw_n:
            logger.info("Bodyweight flag seed: ~%s rows", bw_n)

    bot = Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    bot.session.middleware(ChatTailOutboundMiddleware())
    storage = _build_fsm_storage(settings)
    dp = Dispatcher(storage=storage)
    dp.message.middleware(ClearStateOnMenuMiddleware())
    dp.message.middleware(ChatTailInboundMiddleware())
    dp.callback_query.middleware(EnsureCallbackAnsweredMiddleware())
    dp.include_router(setup_routers())

    scheduler = AsyncIOScheduler(timezone=settings.timezone)
    scheduler.add_job(
        send_morning_reminders,
        "cron",
        minute=0,
        args=[bot, settings],
        id="morning_reminder",
        replace_existing=True,
        misfire_grace_time=3600,
        coalesce=True,
    )
    scheduler.add_job(
        send_missing_nudges,
        "cron",
        minute=8,
        args=[bot, settings],
        id="missing_nudge",
        replace_existing=True,
        misfire_grace_time=3600,
        coalesce=True,
    )
    scheduler.add_job(
        send_evening_recaps,
        "cron",
        minute=5,
        args=[bot, settings],
        id="evening_recap",
        replace_existing=True,
        misfire_grace_time=3600,
        coalesce=True,
    )
    scheduler.add_job(
        send_week_digests,
        "cron",
        minute=10,
        args=[bot, settings],
        id="week_digest",
        replace_existing=True,
        misfire_grace_time=3600,
        coalesce=True,
    )
    scheduler.add_job(
        send_scheduled_backup,
        "cron",
        minute=20,
        args=[bot, settings],
        id="daily_backup",
        replace_existing=True,
        misfire_grace_time=3600,
        coalesce=True,
    )

    async def _crew_sync_job() -> None:
        from app.db.session import SessionLocal
        from app.services.crew import sync_crews

        async with SessionLocal() as session:
            stats = await sync_crews(session, bot)
        logger.info("crew sync: %s", stats)

    scheduler.add_job(
        _crew_sync_job,
        "cron",
        hour="*/6",
        minute=35,
        id="crew_sync",
        replace_existing=True,
        misfire_grace_time=3600,
        coalesce=True,
    )

    from app.services.articles import run_due_articles

    scheduler.add_job(
        run_due_articles,
        "cron",
        minute=25,
        args=[bot, settings],
        id="articles",
        replace_existing=True,
        misfire_grace_time=3600,
        coalesce=True,
    )
    scheduler.start()
    logger.info(
        "Scheduler started (tz=%s) morning@min0 missing_nudge@min8 "
        "week_digest=%s@%sh backup@min20 crew_sync@*/6h articles@min25",
        settings.timezone,
        settings.week_digest_weekday,
        settings.week_digest_hour,
    )

    try:
        await bot.delete_webhook(drop_pending_updates=True)
        me = await bot.get_me()
        logger.info("Bot polling as @%s (id=%s)", me.username, me.id)
        await dp.start_polling(bot)
    finally:
        logger.info("Shutting down")
        scheduler.shutdown(wait=False)
        await storage.close()
        await bot.session.close()


def run() -> None:
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Stopped by keyboard")
    except Exception:
        logging.getLogger("gymflex").exception("Fatal error, process exiting")
        sys.exit(1)


if __name__ == "__main__":
    run()
