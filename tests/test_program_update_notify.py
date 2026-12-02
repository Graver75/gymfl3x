"""One program change produces one group-chat notice."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.db.models import CrewKind
from app.services.agent.apply import apply_agent_draft
from app.services.program_update_notify import (
    format_program_updated_html,
    notify_program_updated,
    origin_ack,
)


def _diff_remove_deadlift() -> dict:
    return {
        "lines": ["День Б: убрать Становая тяга"],
        "exercises_removed": [{"template": "День Б", "name": "Становая тяга"}],
    }


def test_notice_keeps_author_change_and_vote_status():
    html = format_program_updated_html(
        crew_name='ООО "Лагман"',
        author_name="Илья",
        summary_html="<b>📅 День Б</b>\n<i>убрать</i>\n  ➖ Становая тяга",
        vote_enabled=False,
    )
    assert "ООО" in html and "Лагман" in html
    assert "Автор: Илья" in html
    assert "Становая тяга" in html
    assert "Голосование выкл. — изменения уже в программе." in html
    assert "уведомление ушло" not in html


def test_origin_ack_is_the_only_copy_inside_the_group():
    notice = {
        "text": "✅ <b>Программа «ООО Лагман» обновлена</b>\nАвтор: Илья",
        "sent": False,
        "inplace": True,
    }
    assert origin_ack(notice) == notice["text"]


@pytest.mark.asyncio
async def test_notify_sends_once_from_another_chat_and_skips_when_already_there():
    session = AsyncMock()
    bot = AsyncMock()
    chat = SimpleNamespace(chat_id=-100)
    diff = _diff_remove_deadlift()

    with patch(
        "app.services.program_update_notify.active_group_for_crew",
        new=AsyncMock(return_value=chat),
    ):
        remote = await notify_program_updated(
            bot,
            session,
            crew_id=1,
            crew_name="ООО Лагман",
            author_name="Илья",
            diff=diff,
            vote_enabled=False,
            origin_chat_id=42,
        )
        local = await notify_program_updated(
            bot,
            session,
            crew_id=1,
            crew_name="ООО Лагман",
            author_name="Илья",
            diff=diff,
            vote_enabled=False,
            origin_chat_id=-100,
        )

    assert remote["sent"] is True
    assert remote["inplace"] is False
    assert local["sent"] is False
    assert local["inplace"] is True
    assert local["text"] == remote["text"]
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.args[0] == -100
    assert "Становая тяга" in bot.send_message.await_args.args[1]
    assert "Голосование выкл." in bot.send_message.await_args.args[1]


def _draft_row():
    return SimpleNamespace(
        id=9,
        status="submitted",
        crew_id=1,
        new_name=None,
        draft_json="{}",
        base_json="{}",
        seed_json="",
        updated_at=None,
    )


@pytest.mark.asyncio
async def test_one_trainer_change_in_group_chat_is_one_notice():
    """Apply pressed in the crew chat must not also push a second message."""
    session = AsyncMock()
    session.add = MagicMock()
    session.flush = AsyncMock()
    user = SimpleNamespace(id=1, display_name="Илья", short_code="И")
    draft = _draft_row()
    bot = AsyncMock()
    chat = SimpleNamespace(chat_id=-100)
    agent_data = {
        "templates": [
            {
                "key": "t1",
                "name": "День Б",
                "exercises": [{"name": "Жим"}],
            }
        ],
        "schedule": {},
    }

    with (
        patch(
            "app.services.program_vote.is_program_vote_enabled",
            new=AsyncMock(return_value=False),
        ),
        patch("app.services.agent.apply.draft_dict", return_value=agent_data),
        patch(
            "app.services.agent.apply.base_dict",
            return_value={"templates": [], "schedule": {}},
        ),
        patch(
            "app.services.agent.apply.compute_diff",
            return_value=_diff_remove_deadlift(),
        ),
        patch("app.services.agent.apply.diff_is_empty", return_value=False),
        patch(
            "app.services.agent.apply.get_crew",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    id=1, name="ООО Лагман", kind=CrewKind.group.value
                )
            ),
        ),
        patch(
            "app.services.agent.apply.cancel_open_proposals",
            new=AsyncMock(return_value=[]),
        ),
        patch("app.services.agent.apply.apply_draft_dict", new=AsyncMock()),
        patch(
            "app.services.program_update_notify.active_group_for_crew",
            new=AsyncMock(return_value=chat),
        ),
    ):
        result = await apply_agent_draft(
            session, draft, user, bot=bot, origin_chat_id=-100
        )

    assert result["ok"] is True
    assert result["notice_inplace"] is True
    assert result["notice_sent"] is False
    bot.send_message.assert_not_called()
    shown = origin_ack(
        {
            "text": result["notice_html"],
            "sent": result["notice_sent"],
            "inplace": result["notice_inplace"],
        }
    )
    assert shown == result["notice_html"]
    assert "Автор: Илья" in shown
    assert "День Б" in shown
    assert "Становая тяга" in shown
    assert "Голосование выкл." in shown
    assert "уведомление ушло" not in shown


@pytest.mark.asyncio
async def test_trainer_change_from_private_sends_exactly_one_group_message():
    session = AsyncMock()
    session.add = MagicMock()
    session.flush = AsyncMock()
    user = SimpleNamespace(id=1, display_name="Илья", short_code="И")
    draft = _draft_row()
    bot = AsyncMock()
    chat = SimpleNamespace(chat_id=-100)

    with (
        patch(
            "app.services.program_vote.is_program_vote_enabled",
            new=AsyncMock(return_value=False),
        ),
        patch(
            "app.services.agent.apply.draft_dict",
            return_value={"templates": [{"name": "День Б"}], "schedule": {}},
        ),
        patch(
            "app.services.agent.apply.base_dict",
            return_value={"templates": [], "schedule": {}},
        ),
        patch(
            "app.services.agent.apply.compute_diff",
            return_value=_diff_remove_deadlift(),
        ),
        patch("app.services.agent.apply.diff_is_empty", return_value=False),
        patch(
            "app.services.agent.apply.get_crew",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    id=1, name="ООО Лагман", kind=CrewKind.group.value
                )
            ),
        ),
        patch(
            "app.services.agent.apply.cancel_open_proposals",
            new=AsyncMock(return_value=[]),
        ),
        patch("app.services.agent.apply.apply_draft_dict", new=AsyncMock()),
        patch(
            "app.services.program_update_notify.active_group_for_crew",
            new=AsyncMock(return_value=chat),
        ),
    ):
        result = await apply_agent_draft(
            session, draft, user, bot=bot, origin_chat_id=42
        )

    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.args[0] == -100
    assert bot.send_message.await_args.args[1] == result["notice_html"]
    ack = origin_ack(
        {
            "text": result["notice_html"],
            "sent": True,
            "inplace": False,
        }
    )
    assert "В чат тусовки ушло это же сообщение." in ack
    assert ack.count("Становая тяга") == 1
