"""Admin-initiated outbound messages: send, list, status, reply mark."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError, TelegramBadRequest
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AdminOutboundMessage, GroupChat, User
from app.services.chat_tail import normalize_tail_text

logger = logging.getLogger("gymflex.admin_outbound")

MAX_TEXT = 3500
MAX_REPLY = 280
MAX_KEEP = 200


async def send_admin_message(
    bot: Bot,
    session: AsyncSession,
    *,
    admin_user_id: int,
    text: str,
    chat_id: int | None = None,
    user_id: int | None = None,
    group_chat_db_id: int | None = None,
    parse_mode: str | None = "HTML",
) -> AdminOutboundMessage:
    """Resolve target, send, persist outbound row. Never raises to caller for TG errors."""
    body = (text or "").strip()
    if len(body) > MAX_TEXT:
        body = body[: MAX_TEXT - 1] + "…"
    if not body:
        raise ValueError("Пустой текст.")

    dest_kind = "dm"
    tg_chat_id: int | None = chat_id
    uid: int | None = user_id
    gid_db: int | None = group_chat_db_id

    if gid_db is not None:
        g = await session.get(GroupChat, int(gid_db))
        if g is None:
            raise ValueError(f"Группа group_chat_id={gid_db} не найдена.")
        dest_kind = "group"
        tg_chat_id = int(g.chat_id)
        gid_db = int(g.id)
    elif uid is not None:
        u = await session.get(User, int(uid))
        if u is None:
            raise ValueError(f"Юзер user_id={uid} не найден.")
        dest_kind = "dm"
        tg_chat_id = int(u.telegram_id)
        uid = int(u.id)
    elif tg_chat_id is not None:
        tg_chat_id = int(tg_chat_id)
        dest_kind = "group" if tg_chat_id < 0 else "dm"
        if dest_kind == "dm":
            u = (
                await session.execute(
                    select(User).where(User.telegram_id == tg_chat_id).limit(1)
                )
            ).scalar_one_or_none()
            if u is not None:
                uid = int(u.id)
        else:
            g = (
                await session.execute(
                    select(GroupChat).where(GroupChat.chat_id == tg_chat_id).limit(1)
                )
            ).scalar_one_or_none()
            if g is not None:
                gid_db = int(g.id)
    else:
        raise ValueError("Нужен user_id, group_chat_id или chat_id.")

    assert tg_chat_id is not None
    row = AdminOutboundMessage(
        admin_user_id=int(admin_user_id),
        dest_kind=dest_kind,
        chat_id=tg_chat_id,
        user_id=uid,
        group_chat_db_id=gid_db,
        text=body,
        status="failed",
        sent_at=datetime.now(timezone.utc),
    )
    session.add(row)
    await session.flush()

    try:
        kwargs: dict[str, Any] = {}
        if parse_mode:
            kwargs["parse_mode"] = parse_mode
        sent = await bot.send_message(tg_chat_id, body, **kwargs)
        row.tg_message_id = int(sent.message_id)
        row.status = "sent"
        row.error = None
    except TelegramForbiddenError as exc:
        row.status = "blocked"
        row.error = str(exc)[:300]
    except TelegramBadRequest as exc:
        # Retry without HTML if parse failed
        if parse_mode and "parse" in str(exc).lower():
            try:
                sent = await bot.send_message(tg_chat_id, body)
                row.tg_message_id = int(sent.message_id)
                row.status = "sent"
                row.error = None
            except TelegramForbiddenError as exc2:
                row.status = "blocked"
                row.error = str(exc2)[:300]
            except Exception as exc2:
                row.status = "failed"
                row.error = str(exc2)[:300]
        else:
            row.status = "failed"
            row.error = str(exc)[:300]
    except Exception as exc:
        row.status = "failed"
        row.error = f"{type(exc).__name__}: {exc}"[:300]

    await session.flush()
    await _prune(session)
    return row


async def _prune(session: AsyncSession) -> None:
    from sqlalchemy import delete, func

    total = int(
        (
            await session.execute(
                select(func.count()).select_from(AdminOutboundMessage)
            )
        ).scalar_one()
        or 0
    )
    if total <= MAX_KEEP:
        return
    cut = total - MAX_KEEP
    ids = list(
        (
            await session.execute(
                select(AdminOutboundMessage.id)
                .order_by(AdminOutboundMessage.id.asc())
                .limit(cut)
            )
        )
        .scalars()
        .all()
    )
    if ids:
        await session.execute(
            delete(AdminOutboundMessage).where(AdminOutboundMessage.id.in_(ids))
        )


async def get_outbound(
    session: AsyncSession, outbound_id: int
) -> AdminOutboundMessage | None:
    return await session.get(AdminOutboundMessage, int(outbound_id))


async def list_outbound(
    session: AsyncSession, *, limit: int = 15, admin_user_id: int | None = None
) -> list[AdminOutboundMessage]:
    lim = max(1, min(int(limit), 40))
    q = select(AdminOutboundMessage).order_by(desc(AdminOutboundMessage.id)).limit(lim)
    if admin_user_id is not None:
        q = q.where(AdminOutboundMessage.admin_user_id == int(admin_user_id))
    return list((await session.execute(q)).scalars().all())


async def mark_reply(
    session: AsyncSession,
    *,
    chat_id: int,
    reply_to_message_id: int,
    reply_text: str,
) -> AdminOutboundMessage | None:
    """If reply targets an outbound row, stamp replied_at."""
    row = (
        await session.execute(
            select(AdminOutboundMessage)
            .where(
                AdminOutboundMessage.chat_id == int(chat_id),
                AdminOutboundMessage.tg_message_id == int(reply_to_message_id),
                AdminOutboundMessage.status == "sent",
            )
            .order_by(desc(AdminOutboundMessage.id))
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    preview = normalize_tail_text(reply_text) or ""
    if len(preview) > MAX_REPLY:
        preview = preview[: MAX_REPLY - 1] + "…"
    if row.replied_at is None:
        row.replied_at = datetime.now(timezone.utc)
    row.reply_preview = preview or row.reply_preview
    await session.flush()
    return row


async def check_outbound_status(
    session: AsyncSession,
    row: AdminOutboundMessage,
) -> dict[str, Any]:
    """Refresh reply info from chat_tail (DM) or existing reply fields."""
    if row.status == "sent" and row.replied_at is None and row.dest_kind == "dm":
        from app.db.models import ChatTailMessage

        q = (
            select(ChatTailMessage)
            .where(
                ChatTailMessage.telegram_id == int(row.chat_id),
                ChatTailMessage.role == "user",
                ChatTailMessage.created_at >= row.sent_at,
            )
            .order_by(ChatTailMessage.id.asc())
            .limit(1)
        )
        hit = (await session.execute(q)).scalar_one_or_none()
        if hit is not None:
            row.replied_at = hit.created_at or datetime.now(timezone.utc)
            preview = (hit.content or "")[:MAX_REPLY]
            row.reply_preview = preview
            await session.flush()

    return row_to_dict(row)


def row_to_dict(row: AdminOutboundMessage) -> dict[str, Any]:
    return {
        "id": int(row.id),
        "dest_kind": row.dest_kind,
        "chat_id": int(row.chat_id),
        "user_id": int(row.user_id) if row.user_id is not None else None,
        "group_chat_db_id": (
            int(row.group_chat_db_id) if row.group_chat_db_id is not None else None
        ),
        "text": (row.text or "")[:400],
        "tg_message_id": row.tg_message_id,
        "status": row.status,
        "error": row.error,
        "sent_at": row.sent_at.isoformat() if row.sent_at else None,
        "replied": row.replied_at is not None,
        "replied_at": row.replied_at.isoformat() if row.replied_at else None,
        "reply_preview": row.reply_preview,
    }
