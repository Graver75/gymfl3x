"""chat_group address detection, history format, progress labels, prompt kind."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.agent.tools import TOOL_PROGRESS_RU, tool_progress_label
from app.services.coach_prompts import DEFAULT_TASKS, payload_brief_for
from app.services.group_address import message_addresses_bot, strip_bot_mention


def _msg(
    *,
    text: str = "привет",
    reply_from_id: int | None = None,
    entities: list | None = None,
    caption: str | None = None,
    caption_entities: list | None = None,
) -> MagicMock:
    m = MagicMock()
    m.text = text
    m.caption = caption
    m.entities = entities or []
    m.caption_entities = caption_entities or []
    if reply_from_id is not None:
        m.reply_to_message = SimpleNamespace(
            from_user=SimpleNamespace(id=reply_from_id)
        )
    else:
        m.reply_to_message = None
    return m


def test_addresses_bot_via_reply():
    msg = _msg(reply_from_id=42)
    assert message_addresses_bot(msg, bot_id=42, bot_username="gymfl3x")
    assert not message_addresses_bot(msg, bot_id=99, bot_username="gymfl3x")


def test_addresses_bot_via_mention_entity():
    ent = SimpleNamespace(type="mention", offset=0, length=8)

    def extract_from(text: str) -> str:
        return text[0:8]

    ent.extract_from = extract_from
    msg = _msg(text="@gymfl3x что сегодня?", entities=[ent])
    assert message_addresses_bot(msg, bot_id=1, bot_username="gymfl3x")
    assert not message_addresses_bot(msg, bot_id=1, bot_username="otherbot")


def test_addresses_bot_via_plain_text_mention_without_entities():
    """Clients sometimes omit entities — still react to @username in text."""
    msg = _msg(text="эй @GymFl3x замени жим", entities=[])
    assert message_addresses_bot(msg, bot_id=1, bot_username="gymfl3x")
    assert not message_addresses_bot(msg, bot_id=1, bot_username="otherbot")
    # Do not match prefix of a longer username
    msg2 = _msg(text="@gymfl3xbot привет", entities=[])
    assert not message_addresses_bot(msg2, bot_id=1, bot_username="gymfl3x")


def test_addresses_bot_utf16_entity_after_emoji():
    # 🔥 is one Python char but 2 UTF-16 units → naive slice would miss @bot
    text = "🔥 @gymfl3x план"
    # UTF-16: emoji=2, space=1, @gymfl3x=8 → offset 3, length 8
    ent = SimpleNamespace(type="mention", offset=3, length=8)
    ent.extract_from = MagicMock(side_effect=RuntimeError("broken"))
    msg = _msg(text=text, entities=[ent])
    assert message_addresses_bot(msg, bot_id=1, bot_username="gymfl3x")


def test_addresses_bot_via_text_mention():
    ent = SimpleNamespace(
        type="text_mention",
        user=SimpleNamespace(id=7),
        offset=0,
        length=5,
    )
    msg = _msg(text="ботя привет", entities=[ent])
    assert message_addresses_bot(msg, bot_id=7, bot_username=None)
    assert not message_addresses_bot(msg, bot_id=8, bot_username=None)


def test_plain_group_message_ignored():
    msg = _msg(text="просто болтовня")
    assert not message_addresses_bot(msg, bot_id=1, bot_username="gymfl3x")


def test_strip_bot_mention():
    assert strip_bot_mention("@gymfl3x что по спине?", "gymfl3x") == "что по спине?"
    assert strip_bot_mention("просто текст", "gymfl3x") == "просто текст"
    assert (
        strip_bot_mention("слушай @gymfl3x убери хаммер", "gymfl3x")
        == "слушай убери хаммер"
    )


def test_tool_progress_labels():
    assert tool_progress_label("get_program") == "читаю программу"
    assert tool_progress_label("add_exercise") == "добавляю упражнение"
    assert tool_progress_label("unknown_x") == "unknown_x"
    assert "submit_draft" in TOOL_PROGRESS_RU


def test_chat_group_prompt_kind():
    assert "chat_group" in DEFAULT_TASKS
    assert "тусовк" in DEFAULT_TASKS["chat_group"].lower() or "athletes" in DEFAULT_TASKS[
        "chat_group"
    ]
    brief = payload_brief_for("chat_group")
    assert "athletes" in brief.lower() or "speaker" in brief.lower()


@pytest.mark.asyncio
async def test_group_history_formats_author_name():
    from app.services.nn_group_dialog import load_group_dialog_history

    author = SimpleNamespace(display_name="Илья", short_code="IL")
    row_user = SimpleNamespace(role="user", content="убери хаммер", author=author)
    row_asst = SimpleNamespace(
        role="assistant", content="Ок, черновик готов.", author=None
    )

    session = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = [row_asst, row_user]
    session.execute = AsyncMock(return_value=result)

    # load reverses desc → chronological; mock already returns reversed order
    # Our code does list(reversed(...)) on desc query — so pass desc order
    result.scalars.return_value.all.return_value = [row_asst, row_user]

    hist = await load_group_dialog_history(session, group_chat_id=1, limit=10)
    assert hist[0]["role"] == "user"
    assert hist[0]["content"].startswith("Илья:")
    assert "убери хаммер" in hist[0]["content"]
    assert hist[1]["role"] == "assistant"
    assert hist[1]["content"] == "Ок, черновик готов."


@pytest.mark.asyncio
async def test_progress_callback_invoked_on_emit():
    from app.services.agent.loop import _emit_progress

    calls: list[str] = []

    async def on_progress(text: str) -> None:
        calls.append(text)

    await _emit_progress(on_progress, "Агент · шаг 1/12")
    await _emit_progress(None, "ignored")
    assert calls == ["Агент · шаг 1/12"]


@pytest.mark.asyncio
async def test_throttled_progress_allows_first_two():
    from app.services.coach_delivery import _ThrottledProgress

    edits: list[str] = []
    waiting = AsyncMock()

    async def edit_text(text: str) -> None:
        edits.append(text)

    waiting.edit_text = edit_text
    prog = _ThrottledProgress(waiting, min_interval=60.0)
    await prog("Агент · старт…")
    await prog("Агент · шаг 1/12\n· думаю…")
    await prog("Агент · шаг 2/12\n· читаю программу")  # throttled
    assert edits == [
        "Агент · старт…",
        "Агент · шаг 1/12\n· думаю…",
    ]
