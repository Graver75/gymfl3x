"""Ring buffer of recent private-chat Telegram messages for coach context."""

from __future__ import annotations

import html
import logging
import re
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ChatTailMessage

logger = logging.getLogger("gymflex.chat_tail")

MAX_TAIL_PER_CHAT = 30
MAX_CONTENT = 1200
_TAG_RE = re.compile(r"<[^>]+>")


def normalize_tail_text(raw: str | None) -> str:
    text = html.unescape((raw or "").strip())
    text = _TAG_RE.sub("", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) > MAX_CONTENT:
        text = text[: MAX_CONTENT - 1] + "…"
    return text


async def append_chat_tail(
    session: AsyncSession,
    telegram_id: int,
    *,
    role: str,
    content: str,
    tg_message_id: int | None = None,
) -> None:
    text = normalize_tail_text(content)
    if not text:
        return
    session.add(
        ChatTailMessage(
            telegram_id=telegram_id,
            role=role,
            content=text,
            tg_message_id=tg_message_id,
        )
    )
    await session.flush()
    await _trim_chat_tail(session, telegram_id)


async def update_chat_tail_message(
    session: AsyncSession,
    telegram_id: int,
    *,
    tg_message_id: int,
    content: str,
) -> bool:
    """Update content of an existing bubble (editMessageText)."""
    text = normalize_tail_text(content)
    if not text or tg_message_id is None:
        return False
    result = await session.execute(
        select(ChatTailMessage)
        .where(
            ChatTailMessage.telegram_id == telegram_id,
            ChatTailMessage.tg_message_id == tg_message_id,
        )
        .order_by(ChatTailMessage.id.desc())
        .limit(1)
    )
    row = result.scalar_one_or_none()
    if row is None:
        await append_chat_tail(
            session,
            telegram_id,
            role="bot",
            content=text,
            tg_message_id=tg_message_id,
        )
        return True
    row.content = text
    row.role = "bot"
    await session.flush()
    return True


async def recent_chat_tail(
    session: AsyncSession,
    telegram_id: int,
    *,
    limit: int = 2,
) -> list[dict[str, str]]:
    if limit <= 0:
        return []
    result = await session.execute(
        select(ChatTailMessage)
        .where(ChatTailMessage.telegram_id == telegram_id)
        .order_by(ChatTailMessage.id.desc())
        .limit(limit)
    )
    rows = list(reversed(result.scalars().all()))
    return [{"role": r.role, "content": r.content} for r in rows]


async def _trim_chat_tail(session: AsyncSession, telegram_id: int) -> None:
    result = await session.execute(
        select(ChatTailMessage.id)
        .where(ChatTailMessage.telegram_id == telegram_id)
        .order_by(ChatTailMessage.id.desc())
        .offset(MAX_TAIL_PER_CHAT)
    )
    old_ids = [row[0] for row in result.all()]
    if not old_ids:
        return
    await session.execute(
        delete(ChatTailMessage).where(ChatTailMessage.id.in_(old_ids))
    )


SCREEN_START = "=== экран чата (над вопросом) ==="
SCREEN_END = "=== /экран чата ==="


def format_recent_screen_block(messages: list[dict[str, Any]] | None) -> str:
    """Pretty block for LLM prompt + admin «Отправлено» view."""
    if not messages:
        return ""
    parts: list[str] = [SCREEN_START]
    n = 0
    for m in messages:
        who = "бот" if (m.get("role") or "") == "bot" else "атлет"
        content = (m.get("content") or "").strip()
        if not content:
            continue
        n += 1
        parts.append(f"── {n} · {who} ──")
        parts.append(content)
    if n == 0:
        return ""
    parts.append(SCREEN_END)
    return "\n".join(parts) + "\n\n"


def parse_question_from_prompt(request_text: str | None) -> str | None:
    text = (request_text or "").strip()
    if not text:
        return None
    m = re.search(
        r"Вопрос пользователя:\n(.+?)(?:\n\n|\n=== |\nЗадача:)",
        text,
        flags=re.DOTALL,
    )
    if not m:
        return None
    q = m.group(1).strip()
    return q or None


def parse_recent_screen_from_prompt(
    request_text: str | None,
) -> list[dict[str, str]]:
    """Extract screen bubbles from a logged coach prompt."""
    text = request_text or ""
    start = text.find(SCREEN_START)
    end = text.find(SCREEN_END)
    if start < 0 or end < 0 or end <= start:
        # Legacy plain format
        return _parse_legacy_screen(text)
    body = text[start + len(SCREEN_START) : end].strip()
    out: list[dict[str, str]] = []
    chunks = re.split(r"(?:^|\n)── \d+ · (бот|атлет) ──\n", body)
    # chunks: ['', role1, content1, role2, content2, ...]
    i = 1
    while i + 1 < len(chunks):
        role_ru = chunks[i].strip()
        content = chunks[i + 1].strip()
        if content:
            out.append(
                {
                    "role": "bot" if role_ru == "бот" else "user",
                    "content": content,
                }
            )
        i += 2
    return out


def _parse_legacy_screen(text: str) -> list[dict[str, str]]:
    m = re.search(
        r"Недавние сообщения в чате[^\n]*:\n((?:.+\n)+?)(?:\nЗадача:|\n=== )",
        text,
    )
    if not m:
        return []
    out: list[dict[str, str]] = []
    for line in m.group(1).splitlines():
        mm = re.match(r"\d+\.\s*\[(бот|атлет)\]:\s*(.*)$", line.strip())
        if not mm:
            continue
        out.append(
            {
                "role": "bot" if mm.group(1) == "бот" else "user",
                "content": mm.group(2).strip(),
            }
        )
    return out


def format_chat_log_preview_html(
    request_text: str | None,
    *,
    question_limit: int = 280,
    bubble_limit: int = 220,
) -> str:
    """HTML snippet for admin NN log card (chat kind)."""
    from app import ui_copy as ui

    q = parse_question_from_prompt(request_text)
    bubbles = parse_recent_screen_from_prompt(request_text)
    parts: list[str] = []
    if q:
        q_show = q if len(q) <= question_limit else q[: question_limit - 1] + "…"
        parts.append(f"💬 {ui.b('Вопрос')}")
        parts.append(ui.card(ui.esc(q_show)))
    if bubbles:
        bubble_lines: list[str] = []
        for m in bubbles:
            who = "бот" if m["role"] == "bot" else "атлет"
            icon = "🤖" if m["role"] == "bot" else "👤"
            body = m["content"]
            if len(body) > bubble_limit:
                body = body[: bubble_limit - 1] + "…"
            bubble_lines.append(f"{icon} {ui.b(who)}\n{ui.esc(body)}")
        parts.append("")
        parts.append(f"🖥 {ui.b('Экран чата')} · {len(bubbles)} выше")
        parts.append(ui.card("\n\n".join(bubble_lines)))
    elif q:
        parts.append("")
        parts.append("<i>Экран чата: пусто (хвост ещё не накопился)</i>")
    return "\n".join(parts)
