"""Plan calibration window: N finished sessions per exercise before plan scolding."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AppSetting

SETTING_SESSIONS = "plan_calibration_sessions"
DEFAULT_SESSIONS = 3
MIN_SESSIONS = 1
MAX_SESSIONS = 10


async def get_calibration_sessions(session: AsyncSession) -> int:
    row = await session.get(AppSetting, SETTING_SESSIONS)
    if row and str(row.value or "").strip().isdigit():
        return max(MIN_SESSIONS, min(MAX_SESSIONS, int(row.value)))
    return DEFAULT_SESSIONS


async def set_calibration_sessions(session: AsyncSession, n: int) -> int:
    n = max(MIN_SESSIONS, min(MAX_SESSIONS, int(n)))
    row = await session.get(AppSetting, SETTING_SESSIONS)
    if row is None:
        session.add(AppSetting(key=SETTING_SESSIONS, value=str(n)))
    else:
        row.value = str(n)
    await session.commit()
    return n
