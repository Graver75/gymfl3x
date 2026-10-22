"""Menu taps must not be swallowed by chat FSM handlers."""

from app import ui_copy as ui
from app.middlewares.menu_reset import MAIN_MENU_TEXTS


def test_admin_button_in_main_menu_texts():
    assert ui.BTN_ADMIN in MAIN_MENU_TEXTS
    assert ui.BTN_SETTINGS in MAIN_MENU_TEXTS
    assert ui.BTN_ADM_CHAT_MENU in MAIN_MENU_TEXTS


def test_clear_state_registered_as_outer():
    """Guard: ClearStateOnMenu must be outer_middleware in main.py."""
    from pathlib import Path

    src = Path("app/main.py").read_text(encoding="utf-8")
    assert "outer_middleware(ClearStateOnMenuMiddleware())" in src
    assert "dp.message.middleware(ClearStateOnMenuMiddleware())" not in src
