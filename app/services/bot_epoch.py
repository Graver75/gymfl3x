"""Global floor for attendance / schedule math: never before the bot existed."""

from __future__ import annotations

from datetime import date, datetime
from app.services.clock import today_in_bot_tz
from typing import TYPE_CHECKING

from sqlalchemy import func, select

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

_cached_epoch: date | None = None


def _parse_settings_epoch() -> date | None:
    from app.config import get_settings

    raw = getattr(get_settings(), "bot_epoch_date", None)
    if raw is None or raw == "":
        return None
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if isinstance(raw, datetime):
        return raw.date()
    text = str(raw).strip()
    if not text:
        return None
    return date.fromisoformat(text[:10])


async def get_bot_epoch_date(session: AsyncSession | None = None) -> date:
    """Earliest calendar day the bot can reason about (launch / first user)."""
    global _cached_epoch
    from_settings = _parse_settings_epoch()
    if from_settings is not None:
        return from_settings
    if _cached_epoch is not None:
        return _cached_epoch

    from app.db.models import User
    from app.db.session import SessionLocal

    async def _load(s: AsyncSession) -> date | None:
        val = (await s.execute(select(func.min(User.created_at)))).scalar_one_or_none()
        if val is None:
            return None
        if isinstance(val, datetime):
            return val.date()
        if isinstance(val, date):
            return val
        return None

    if session is not None:
        found = await _load(session)
    else:
        async with SessionLocal() as s:
            found = await _load(s)
    _cached_epoch = found or today_in_bot_tz()
    return _cached_epoch


def clamp_since(proposed: date, epoch: date, *floors: date | None) -> date:
    """Raise proposed start so it is not before epoch or any extra floors."""
    start = proposed if proposed >= epoch else epoch
    for f in floors:
        if f is not None and f > start:
            start = f
    return start


def user_join_date(user: object) -> date | None:
    ca = getattr(user, "created_at", None)
    if ca is None:
        return None
    if isinstance(ca, datetime):
        return ca.date()
    if isinstance(ca, date):
        return ca
    return None


def invalidate_bot_epoch_cache() -> None:
    global _cached_epoch
    _cached_epoch = None
