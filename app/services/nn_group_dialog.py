"""Shared group ↔ bot dialogue history (replies and @mentions)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import NnGroupDialogMessage, User

MAX_GROUP_HISTORY_MESSAGES = 16
MAX_STORED_CONTENT = 8000


async def append_group_turn(
    session: AsyncSession,
    group_chat_id: int,
    *,
    role: str,
    content: str,
    author_user_id: int | None = None,
) -> None:
    text = (content or "").strip()
    if not text:
        return
    if len(text) > MAX_STORED_CONTENT:
        text = text[: MAX_STORED_CONTENT - 1] + "…"
    session.add(
        NnGroupDialogMessage(
            group_chat_id=group_chat_id,
            author_user_id=author_user_id if role == "user" else None,
            role=role,
            content=text,
        )
    )
    await session.flush()


async def load_group_dialog_history(
    session: AsyncSession,
    group_chat_id: int,
    *,
    limit: int = MAX_GROUP_HISTORY_MESSAGES,
) -> list[dict[str, str]]:
    """Return API turns; user content prefixed with author display name."""
    q = (
        select(NnGroupDialogMessage)
        .where(NnGroupDialogMessage.group_chat_id == group_chat_id)
        .options(selectinload(NnGroupDialogMessage.author))
        .order_by(NnGroupDialogMessage.id.desc())
        .limit(limit)
    )
    result = await session.execute(q)
    rows = list(reversed(result.scalars().all()))
    out: list[dict[str, str]] = []
    for r in rows:
        content = r.content or ""
        if r.role == "user":
            name = _author_name(r.author)
            content = f"{name}: {content}" if name else content
        out.append({"role": r.role, "content": content})
    return out


def _author_name(user: User | None) -> str:
    if user is None:
        return ""
    return (user.display_name or user.short_code or "").strip()


def history_for_api(messages: list[dict[str, str]]) -> list[dict[str, Any]]:
    return [{"role": m["role"], "content": m["content"]} for m in messages]


def format_user_history_content(display_name: str, text: str) -> str:
    """Store raw question; load_group_dialog_history adds the name prefix."""
    return (text or "").strip()
