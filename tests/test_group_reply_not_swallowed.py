"""Group reply-to-bot must reach the agent handler (not only outbound mark)."""

from __future__ import annotations

import inspect

from app.handlers import group as group_mod


def test_no_separate_reply_only_outbound_handler():
    """Regression: a reply-only handler before group_addressed_to_bot swallowed
    every group reply, so chat_group never ran on «ответ на сообщение бота».
    """
    names = [
        getattr(cb.callback, "__name__", "")
        for cb in group_mod.router.message.handlers
    ]
    assert "group_mark_admin_outbound_reply" not in names
    assert "group_addressed_to_bot" in names


def test_group_addressed_handler_marks_outbound_inline():
    src = inspect.getsource(group_mod.group_addressed_to_bot)
    assert "mark_reply" in src
    assert "message_addresses_bot" in src
