"""Calendar 'today' in the bot timezone — not the host's date.today()."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

_DEFAULT_TZ = "Europe/Moscow"


def bot_timezone_name() -> str:
    try:
        from app.config import get_settings

        name = (get_settings().timezone or _DEFAULT_TZ).strip() or _DEFAULT_TZ
        return name
    except Exception:
        return _DEFAULT_TZ


def today_in_bot_tz() -> date:
    """'Today' as the athlete sees it (settings.timezone, default Europe/Moscow)."""
    return datetime.now(ZoneInfo(bot_timezone_name())).date()
