"""Global toggle: crew program changes go through group vote or apply directly."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AppSetting

SETTING_VOTE_ENABLED = "program_vote_enabled"


async def is_program_vote_enabled(session: AsyncSession) -> bool:
    """Default OFF — bot applies crew program changes immediately."""
    row = await session.get(AppSetting, SETTING_VOTE_ENABLED)
    if row is None or not str(row.value or "").strip():
        return False
    return str(row.value).strip().lower() in {"1", "true", "yes", "on"}


async def set_program_vote_enabled(session: AsyncSession, enabled: bool) -> bool:
    value = "1" if enabled else "0"
    row = await session.get(AppSetting, SETTING_VOTE_ENABLED)
    if row is None:
        session.add(AppSetting(key=SETTING_VOTE_ENABLED, value=value))
    else:
        row.value = value
    return enabled
