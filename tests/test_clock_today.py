"""today_in_bot_tz follows settings.timezone, not the host calendar."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

from app.services.clock import today_in_bot_tz


def test_today_follows_moscow_when_utc_host(monkeypatch):
    import app.services.clock as clock

    class _S:
        timezone = "Europe/Moscow"

    monkeypatch.setattr(clock, "bot_timezone_name", lambda: "Europe/Moscow")
    # Just assert it returns a date equal to Moscow's today
    expected = datetime.now(ZoneInfo("Europe/Moscow")).date()
    assert today_in_bot_tz() == expected
    assert isinstance(today_in_bot_tz(), date)
