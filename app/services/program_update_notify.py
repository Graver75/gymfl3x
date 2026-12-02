"""Single group-chat notice when a crew program actually changes.

Every apply path (trainer, proposal form, admin direct edit) must send the
group message through ``notify_program_updated``. If the action already
happens in that group chat, the caller shows ``text`` in place and this
function does not send a second copy.
"""

from __future__ import annotations

import logging
from typing import Any

from aiogram import Bot
from sqlalchemy.ext.asyncio import AsyncSession

from app import ui_copy as ui
from app.services.crew import get_crew
from app.services.program_diff_format import format_program_diff
from app.services.program_proposal import active_group_for_crew
from app.services.program_vote import is_program_vote_enabled

logger = logging.getLogger("gymflex.program_update_notify")


def format_program_updated_html(
    *,
    crew_name: str,
    author_name: str | None,
    summary_html: str,
    vote_enabled: bool,
) -> str:
    """One announcement: program, author, what changed, vote status."""
    who = ui.esc((author_name or "").strip() or "—")
    if vote_enabled:
        vote_line = (
            "Голосование вкл. — правку применили сразу, без общего «Да»."
        )
    else:
        vote_line = "Голосование выкл. — изменения уже в программе."
    body = (summary_html or "").strip() or "Изменения применены."
    return (
        f"{ui.ICO_DONE} <b>Программа «{ui.esc(crew_name)}» обновлена</b>\n"
        f"Автор: {who}\n"
        f"{vote_line}\n\n"
        f"{body}"
    )


def origin_ack(notice: dict[str, Any]) -> str:
    """Text for the chat where the person pressed apply.

    The linked group already has ``notice['text']`` when ``sent`` is true,
    so the footnote only explains that — it is not a second copy of the body.
    When the apply happened in the group itself (``inplace``), this is the
    only copy.
    """
    text = str(notice.get("text") or "")
    if notice.get("inplace"):
        return text
    if notice.get("sent"):
        return text + "\n\n<i>В чат тусовки ушло это же сообщение.</i>"
    return text + "\n\n<i>Чат тусовки не привязан — в группу ничего не ушло.</i>"


async def notify_program_updated(
    bot: Bot | None,
    session: AsyncSession,
    *,
    crew_id: int,
    crew_name: str | None = None,
    author_name: str | None = None,
    diff: dict[str, Any] | None = None,
    summary_html: str | None = None,
    vote_enabled: bool | None = None,
    origin_chat_id: int | None = None,
) -> dict[str, Any]:
    """Build the notice and send it to the crew chat at most once.

    Returns ``{text, sent, inplace, chat_id}``. ``inplace`` means
    ``origin_chat_id`` is the linked group, so the caller must show ``text``
    there and nothing else is sent.
    """
    if not (crew_name or "").strip():
        crew = await get_crew(session, int(crew_id))
        crew_name = crew.name if crew is not None else "программа"
    if vote_enabled is None:
        vote_enabled = await is_program_vote_enabled(session)
    if summary_html is None:
        summary_html = format_program_diff(diff or {}, html=True)
    text = format_program_updated_html(
        crew_name=str(crew_name),
        author_name=author_name,
        summary_html=summary_html,
        vote_enabled=bool(vote_enabled),
    )
    chat = await active_group_for_crew(session, int(crew_id))
    chat_id = int(chat.chat_id) if chat is not None else None
    out: dict[str, Any] = {
        "text": text,
        "sent": False,
        "inplace": False,
        "chat_id": chat_id,
    }
    if chat_id is None or bot is None:
        return out
    if origin_chat_id is not None and int(origin_chat_id) == chat_id:
        out["inplace"] = True
        return out
    try:
        await bot.send_message(chat_id, text, parse_mode="HTML")
    except Exception:
        logger.exception("program update notify failed crew=%s", crew_id)
        return out
    out["sent"] = True
    return out
