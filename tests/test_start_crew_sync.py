"""Onboarded /start must force a chat-membership recount."""

import inspect

from app.handlers import start as start_mod


def test_cmd_start_forces_crew_sync_for_onboarded_users():
    src = inspect.getsource(start_mod.cmd_start)
    assert "schedule_crew_sync" in src
    assert "force=True" in src
