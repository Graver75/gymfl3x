"""Admin-tunable how many nn_dialog turns go into coach requests."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AppSetting

SETTING_DIGEST = "nn_dialog_hist_digest"
SETTING_CHAT = "nn_dialog_hist_chat"

# week / month / exercise (and similar personal digests that keep history)
DEFAULT_DIGEST = 6
# free-form chat
DEFAULT_CHAT = 16

MIN_TURNS = 0
MAX_TURNS = 40

DIGEST_PRESETS = (0, 2, 4, 6, 8, 12)
CHAT_PRESETS = (0, 4, 8, 12, 16, 24)


@dataclass(frozen=True)
class DialogHistoryLimits:
    digest: int = DEFAULT_DIGEST
    chat: int = DEFAULT_CHAT


def _clamp(n: int) -> int:
    return max(MIN_TURNS, min(MAX_TURNS, int(n)))


async def _get_int(session: AsyncSession, key: str, default: int) -> int:
    row = await session.get(AppSetting, key)
    if row and str(row.value or "").strip().isdigit():
        return _clamp(int(row.value))
    return _clamp(default)


async def get_dialog_history_limits(session: AsyncSession) -> DialogHistoryLimits:
    return DialogHistoryLimits(
        digest=await _get_int(session, SETTING_DIGEST, DEFAULT_DIGEST),
        chat=await _get_int(session, SETTING_CHAT, DEFAULT_CHAT),
    )


async def set_dialog_history_digest(session: AsyncSession, n: int) -> int:
    n = _clamp(n)
    row = await session.get(AppSetting, SETTING_DIGEST)
    if row is None:
        session.add(AppSetting(key=SETTING_DIGEST, value=str(n)))
    else:
        row.value = str(n)
    await session.commit()
    return n


async def set_dialog_history_chat(session: AsyncSession, n: int) -> int:
    n = _clamp(n)
    row = await session.get(AppSetting, SETTING_CHAT)
    if row is None:
        session.add(AppSetting(key=SETTING_CHAT, value=str(n)))
    else:
        row.value = str(n)
    await session.commit()
    return n
