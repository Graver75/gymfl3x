"""List / close workout sessions + stale auto-remind / auto-close."""

from __future__ import annotations

import logging
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Any

from aiogram import Bot
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import Settings, get_settings
from app.db.models import SessionStatus, User, WorkoutSession
from app.db.session import SessionLocal
from app.services.reminders import _already_sent, _mark_sent
from app.services.timeutil import utc_now

logger = logging.getLogger("gymflex.session_ops")

EMPTY_AUTO_CLOSE_HOURS = 12.0
WITH_SETS_REMIND_HOURS = 4.0
WITH_SETS_AUTO_CLOSE_HOURS = 24.0


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def session_age_hours(ws: WorkoutSession, *, now: datetime | None = None) -> float | None:
    started = _aware(ws.started_at)
    if started is None:
        return None
    now = now or datetime.now(timezone.utc)
    return (now - started).total_seconds() / 3600.0


def exercise_names_summary(ws: WorkoutSession, *, limit: int = 3) -> list[str]:
    """Unique exercise names in log order (first appearance)."""
    seen: OrderedDict[str, None] = OrderedDict()
    for s in ws.sets or []:
        name = (s.exercise_name or "").strip()
        if name and name not in seen:
            seen[name] = None
        if len(seen) >= limit:
            break
    return list(seen.keys())


def session_brief(ws: WorkoutSession, *, now: datetime | None = None) -> dict[str, Any]:
    names = exercise_names_summary(ws, limit=8)
    return {
        "id": int(ws.id),
        "status": str(getattr(ws.status, "value", ws.status)),
        "date": str(ws.session_date) if ws.session_date else None,
        "started_at": ws.started_at.isoformat() if ws.started_at else None,
        "finished_at": ws.finished_at.isoformat() if ws.finished_at else None,
        "age_hours": (
            round(h, 1) if (h := session_age_hours(ws, now=now)) is not None else None
        ),
        "template": getattr(ws.template, "name", None) if ws.template else None,
        "sets_n": len(ws.sets or []),
        "exercises": names,
        "exercises_preview": names[:3],
    }


async def load_session(
    session: AsyncSession,
    session_id: int,
    *,
    with_sets: bool = True,
) -> WorkoutSession | None:
    opts = [selectinload(WorkoutSession.template), selectinload(WorkoutSession.user)]
    if with_sets:
        opts.append(selectinload(WorkoutSession.sets))
    return (
        await session.execute(
            select(WorkoutSession)
            .where(WorkoutSession.id == int(session_id))
            .options(*opts)
        )
    ).scalar_one_or_none()


async def list_sessions_for_user(
    session: AsyncSession,
    user_id: int,
    *,
    status: str | None = None,
    limit: int = 15,
) -> list[WorkoutSession]:
    lim = max(1, min(int(limit), 40))
    q = (
        select(WorkoutSession)
        .where(WorkoutSession.user_id == int(user_id))
        .options(
            selectinload(WorkoutSession.template),
            selectinload(WorkoutSession.sets),
        )
        .order_by(WorkoutSession.id.desc())
        .limit(lim)
    )
    if status:
        try:
            st = SessionStatus(status)
        except ValueError:
            st = None
        if st is not None:
            q = q.where(WorkoutSession.status == st)
    return list((await session.execute(q)).scalars().all())


async def close_session(
    session: AsyncSession,
    session_id: int,
    *,
    owner_user_id: int | None = None,
    as_status: SessionStatus | None = None,
) -> tuple[WorkoutSession | None, str | None]:
    """Close an active session. owner_user_id set → must match. Returns (ws, error)."""
    ws = await load_session(session, session_id, with_sets=True)
    if ws is None:
        return None, "Сессия не найдена."
    if owner_user_id is not None and int(ws.user_id) != int(owner_user_id):
        return None, "Это не твоя сессия."
    if ws.status != SessionStatus.active:
        return ws, f"Сессия уже {getattr(ws.status, 'value', ws.status)}."
    has_sets = bool(ws.sets)
    target = as_status
    if target is None:
        target = SessionStatus.finished if has_sets else SessionStatus.skipped
    if target not in {SessionStatus.finished, SessionStatus.skipped}:
        return None, "status: finished|skipped"
    ws.status = target
    ws.finished_at = utc_now()
    await session.commit()
    # Reload with sets so callers can build brief without lazy IO
    ws = await load_session(session, session_id, with_sets=True)
    return ws, None


def _remind_kind(session_id: int) -> str:
    # RecapSent.kind VARCHAR(32)
    return f"srem_{int(session_id)}"[:32]


def _close_kind(session_id: int) -> str:
    return f"sauto_{int(session_id)}"[:32]


def _anchor_date(ws: WorkoutSession) -> Any:
    if ws.session_date is not None:
        return ws.session_date
    started = _aware(ws.started_at)
    if started is not None:
        return started.date()
    return utc_now().date()


async def process_stale_sessions(bot: Bot, settings: Settings | None = None) -> dict[str, int]:
    """Cron: empty→skip@12h; with sets→remind@4h, finish@24h (+ brief DM)."""
    settings = settings or get_settings()
    now = datetime.now(timezone.utc)
    stats = {"reminded": 0, "closed_empty": 0, "closed_full": 0, "dm_fail": 0}

    async with SessionLocal() as session:
        rows = list(
            (
                await session.execute(
                    select(WorkoutSession)
                    .where(WorkoutSession.status == SessionStatus.active)
                    .options(
                        selectinload(WorkoutSession.user),
                        selectinload(WorkoutSession.sets),
                        selectinload(WorkoutSession.template),
                    )
                )
            )
            .scalars()
            .all()
        )
        for ws in rows:
            age = session_age_hours(ws, now=now)
            if age is None:
                continue
            user = ws.user
            if user is None:
                user = await session.get(User, int(ws.user_id))
            tg = int(user.telegram_id) if user and user.telegram_id else None
            has_sets = bool(ws.sets)
            names = exercise_names_summary(ws, limit=3)
            names_s = ", ".join(names) if names else "—"
            day = _anchor_date(ws)

            try:
                if not has_sets:
                    if age < EMPTY_AUTO_CLOSE_HOURS:
                        continue
                    ws.status = SessionStatus.skipped
                    ws.finished_at = utc_now()
                    await session.commit()
                    stats["closed_empty"] += 1
                    if tg:
                        try:
                            await bot.send_message(
                                tg,
                                f"Пустая сессия от {day} закрыта автоматически "
                                f"(не было подходов ~{age:.0f}ч).",
                            )
                        except Exception:
                            stats["dm_fail"] += 1
                            logger.debug(
                                "stale empty DM failed session=%s", ws.id, exc_info=True
                            )
                    continue

                # With sets
                if age >= WITH_SETS_AUTO_CLOSE_HOURS:
                    if tg and not await _already_sent(
                        session, tg, day, _close_kind(ws.id)
                    ):
                        # mark before send so we don't spam on send fail loops after close
                        await _mark_sent(session, tg, day, _close_kind(ws.id))
                        await session.commit()
                    ws.status = SessionStatus.finished
                    ws.finished_at = utc_now()
                    await session.commit()
                    stats["closed_full"] += 1
                    if tg:
                        try:
                            await bot.send_message(
                                tg,
                                f"Сессия от {day} закрыта автоматически (~{age:.0f}ч). "
                                f"Были: {names_s}. Если ещё качаешься — начни новую.",
                            )
                        except Exception:
                            stats["dm_fail"] += 1
                            logger.debug(
                                "stale full DM failed session=%s", ws.id, exc_info=True
                            )
                    continue

                if age >= WITH_SETS_REMIND_HOURS and tg:
                    kind = _remind_kind(ws.id)
                    if await _already_sent(session, tg, day, kind):
                        continue
                    try:
                        await bot.send_message(
                            tg,
                            f"Сессия ещё открыта (~{age:.0f}ч). Там: {names_s}. "
                            f"Закрой в боте или напиши «закрой сессию».",
                        )
                        await _mark_sent(session, tg, day, kind)
                        await session.commit()
                        stats["reminded"] += 1
                    except Exception:
                        stats["dm_fail"] += 1
                        logger.debug(
                            "stale remind DM failed session=%s", ws.id, exc_info=True
                        )
            except Exception:
                logger.exception("stale session process failed id=%s", ws.id)
                try:
                    await session.rollback()
                except Exception:
                    pass

    if any(stats.values()):
        logger.info("stale sessions: %s", stats)
    return stats
