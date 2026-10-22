"""Persist unhandled bot handler crashes for admin-chat inspection."""

from __future__ import annotations

import logging
import traceback as tb_mod
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import BotErrorLog, User

logger = logging.getLogger("gymflex.bot_errors")

MAX_KEEP = 300
MAX_TRACE = 6000
MAX_MSG = 500
MAX_CLIP = 240


def _clip(s: str | None, n: int = MAX_CLIP) -> str | None:
    if s is None:
        return None
    t = str(s).strip()
    if not t:
        return None
    return t if len(t) <= n else t[: n - 1] + "…"


def _exc_type(exc: BaseException) -> str:
    return type(exc).__name__[:128]


def _format_tb(exc: BaseException) -> str:
    try:
        lines = tb_mod.format_exception(type(exc), exc, exc.__traceback__)
        raw = "".join(lines)
    except Exception:
        raw = str(exc)
    if len(raw) > MAX_TRACE:
        return raw[: MAX_TRACE - 20] + "\n…(truncated)"
    return raw


def _handler_from_tb(exc: BaseException) -> str | None:
    """Best-effort: last frame under app/handlers or app/services."""
    try:
        frames = tb_mod.extract_tb(exc.__traceback__) or []
    except Exception:
        return None
    for fr in reversed(frames):
        path = (fr.filename or "").replace("\\", "/")
        if "/app/" not in path and not path.endswith(".py"):
            continue
        if "/app/handlers/" in path or path.endswith("/handlers/" + path.split("/")[-1]):
            name = fr.name or "?"
            return _clip(f"{path.rsplit('/', 1)[-1]}:{name}", 128)
        if "/app/" in path:
            name = fr.name or "?"
            return _clip(f"{path.rsplit('/', 1)[-1]}:{name}", 128)
    if frames:
        fr = frames[-1]
        return _clip(f"{(fr.filename or '?').rsplit('/', 1)[-1]}:{fr.name or '?'}", 128)
    return None


def extract_update_context(update: Any) -> dict[str, Any]:
    """Pull telegram_id / chat / callback / text from aiogram Update."""
    kind: str | None = None
    telegram_id: int | None = None
    chat_id: int | None = None
    callback_data: str | None = None
    message_text: str | None = None

    try:
        if getattr(update, "callback_query", None):
            cq = update.callback_query
            kind = "callback_query"
            if cq.from_user is not None:
                telegram_id = int(cq.from_user.id)
            if cq.message is not None and cq.message.chat is not None:
                chat_id = int(cq.message.chat.id)
            callback_data = _clip(cq.data, 256)
        elif getattr(update, "message", None):
            msg = update.message
            kind = "message"
            if msg.from_user is not None:
                telegram_id = int(msg.from_user.id)
            if msg.chat is not None:
                chat_id = int(msg.chat.id)
            message_text = _clip(msg.text or msg.caption, 256)
        elif getattr(update, "edited_message", None):
            msg = update.edited_message
            kind = "edited_message"
            if msg.from_user is not None:
                telegram_id = int(msg.from_user.id)
            if msg.chat is not None:
                chat_id = int(msg.chat.id)
            message_text = _clip(msg.text or msg.caption, 256)
        elif getattr(update, "inline_query", None):
            iq = update.inline_query
            kind = "inline_query"
            if iq.from_user is not None:
                telegram_id = int(iq.from_user.id)
            message_text = _clip(iq.query, 256)
    except Exception:
        logger.debug("extract_update_context failed", exc_info=True)

    return {
        "update_kind": kind,
        "telegram_id": telegram_id,
        "chat_id": chat_id,
        "callback_data": callback_data,
        "message_text": message_text,
    }


async def _resolve_user_id(
    session: AsyncSession, telegram_id: int | None
) -> int | None:
    if telegram_id is None:
        return None
    try:
        uid = (
            await session.execute(
                select(User.id).where(User.telegram_id == int(telegram_id)).limit(1)
            )
        ).scalar_one_or_none()
        return int(uid) if uid is not None else None
    except Exception:
        return None


async def _prune(session: AsyncSession) -> None:
    total = int(
        (
            await session.execute(select(func.count()).select_from(BotErrorLog))
        ).scalar_one()
        or 0
    )
    if total <= MAX_KEEP:
        return
    cut = total - MAX_KEEP
    oldest_ids = list(
        (
            await session.execute(
                select(BotErrorLog.id).order_by(BotErrorLog.id.asc()).limit(cut)
            )
        )
        .scalars()
        .all()
    )
    if oldest_ids:
        await session.execute(
            delete(BotErrorLog).where(BotErrorLog.id.in_(oldest_ids))
        )


async def record_bot_error(
    session: AsyncSession,
    *,
    exc: BaseException,
    update: Any = None,
    handler: str | None = None,
) -> BotErrorLog | None:
    """Insert one crash row; prune; commit. Never raises."""
    try:
        ctx = extract_update_context(update) if update is not None else {}
        telegram_id = ctx.get("telegram_id")
        user_id = await _resolve_user_id(session, telegram_id)
        row = BotErrorLog(
            exc_type=_exc_type(exc),
            message=_clip(str(exc), MAX_MSG),
            traceback=_format_tb(exc),
            update_kind=ctx.get("update_kind"),
            handler=handler or _handler_from_tb(exc),
            user_id=user_id,
            telegram_id=telegram_id,
            chat_id=ctx.get("chat_id"),
            callback_data=ctx.get("callback_data"),
            message_text=ctx.get("message_text"),
        )
        session.add(row)
        await session.flush()
        await _prune(session)
        await session.commit()
        await session.refresh(row)
        return row
    except Exception:
        logger.exception("Failed to persist bot error")
        try:
            await session.rollback()
        except Exception:
            pass
        return None


async def list_bot_errors(
    session: AsyncSession,
    *,
    limit: int = 15,
    since_hours: int | None = None,
) -> tuple[list[BotErrorLog], int]:
    lim = max(1, min(int(limit), 40))
    q = select(BotErrorLog)
    count_q = select(func.count()).select_from(BotErrorLog)
    if since_hours is not None and int(since_hours) > 0:
        since = datetime.now(timezone.utc) - timedelta(hours=int(since_hours))
        q = q.where(BotErrorLog.created_at >= since)
        count_q = count_q.where(BotErrorLog.created_at >= since)
    total = int((await session.execute(count_q)).scalar_one() or 0)
    rows = list(
        (
            await session.execute(
                q.order_by(desc(BotErrorLog.id)).limit(lim)
            )
        )
        .scalars()
        .all()
    )
    return rows, total


async def get_bot_error(session: AsyncSession, error_id: int) -> BotErrorLog | None:
    return await session.get(BotErrorLog, int(error_id))


async def delete_bot_error(session: AsyncSession, error_id: int) -> bool:
    """Delete one crash row. Returns True if a row was removed."""
    row = await session.get(BotErrorLog, int(error_id))
    if row is None:
        return False
    await session.delete(row)
    await session.commit()
    return True


async def clear_bot_errors(
    session: AsyncSession,
    *,
    older_than_hours: int | None = None,
) -> int:
    """Delete all crash rows, or only those older than N hours. Returns deleted count."""
    q = select(func.count()).select_from(BotErrorLog)
    if older_than_hours is not None and int(older_than_hours) > 0:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=int(older_than_hours))
        q = q.where(BotErrorLog.created_at < cutoff)
        total = int((await session.execute(q)).scalar_one() or 0)
        if total <= 0:
            return 0
        await session.execute(
            delete(BotErrorLog).where(BotErrorLog.created_at < cutoff)
        )
    else:
        total = int((await session.execute(q)).scalar_one() or 0)
        if total <= 0:
            return 0
        await session.execute(delete(BotErrorLog))
    await session.commit()
    return total


def row_to_slim(row: BotErrorLog) -> dict[str, Any]:
    return {
        "id": int(row.id),
        "exc_type": row.exc_type,
        "message": (row.message or "")[:160] or None,
        "handler": row.handler,
        "update_kind": row.update_kind,
        "user_id": row.user_id,
        "telegram_id": row.telegram_id,
        "callback_data": row.callback_data,
        "message_text": row.message_text,
        "at": row.created_at.isoformat() if row.created_at else None,
    }


def row_to_detail(row: BotErrorLog) -> dict[str, Any]:
    slim = row_to_slim(row)
    slim["message"] = row.message
    slim["traceback"] = row.traceback
    slim["chat_id"] = row.chat_id
    return slim


def _fmt_at(dt: datetime | None) -> str:
    if dt is None:
        return "—"
    try:
        from zoneinfo import ZoneInfo

        from app.config import get_settings

        tz = ZoneInfo(get_settings().timezone)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local = dt.astimezone(tz)
        return local.strftime("%d.%m %H:%M")
    except Exception:
        return dt.isoformat(timespec="minutes")


def _trigger_line(row: BotErrorLog) -> str | None:
    if row.callback_data:
        return f"callback <code>{_esc(row.callback_data)}</code>"
    if row.message_text:
        return f"текст «{_esc(row.message_text)}»"
    if row.update_kind:
        return _esc(row.update_kind)
    return None


def _esc(s: Any) -> str:
    from app import ui_copy as ui

    return ui.esc("" if s is None else str(s))


def _group_key(row: BotErrorLog) -> tuple[str, str, str]:
    return (
        (row.exc_type or "?")[:64],
        (row.handler or "")[:80],
        ((row.message or "")[:120]),
    )


def format_errors_list_html(
    rows: list[BotErrorLog],
    *,
    total: int,
    since_hours: int | None,
    user_names: dict[int, str] | None = None,
) -> str:
    """Pretty Telegram HTML card for admin_list_errors."""
    names = user_names or {}
    window = f"{int(since_hours)}ч" if since_hours else "все"
    if not rows:
        return (
            f"<b>💥 Ошибки бота</b> · {window}\n"
            f"<i>Пусто — вылетов хендлеров нет.</i>"
        )

    # Group identical crashes (newest first within group).
    groups: list[list[BotErrorLog]] = []
    index: dict[tuple[str, str, str], int] = {}
    for row in rows:
        key = _group_key(row)
        if key in index:
            groups[index[key]].append(row)
        else:
            index[key] = len(groups)
            groups.append([row])

    lines = [
        f"<b>💥 Ошибки бота</b> · {total} за {window}",
        "",
    ]
    for group in groups[:12]:
        head = group[0]
        n = len(group)
        title = f"<b>#{head.id}</b> · <code>{_esc(head.exc_type)}</code>"
        if n > 1:
            ids = ", ".join(f"#{r.id}" for r in group[:4])
            if n > 4:
                ids += "…"
            title += f" · ×{n} <i>({_esc(ids)})</i>"
        lines.append(title)
        if head.handler:
            lines.append(f"· {_esc(head.handler)}")
        msg = (head.message or "").strip()
        if msg:
            lines.append(f"· {_esc(msg[:140])}")
        trig = _trigger_line(head)
        if trig:
            lines.append(f"· {trig}")
        who = None
        if head.user_id is not None:
            label = names.get(int(head.user_id)) or f"#{head.user_id}"
            who = _esc(label)
        when = _fmt_at(head.created_at)
        meta = " · ".join(x for x in (who, when) if x)
        if meta:
            lines.append(f"· <i>{meta}</i>")
        lines.append("")
    while lines and lines[-1] == "":
        lines.pop()
    lines.append("")
    lines.append("<i>Жми «Ошибка #…» для разбора.</i>")
    return "\n".join(lines)


def format_error_detail_html(
    row: BotErrorLog,
    *,
    user_name: str | None = None,
) -> str:
    """Pretty Telegram HTML card for admin_get_error."""
    lines = [
        f"<b>💥 Ошибка #{row.id}</b> · <code>{_esc(row.exc_type)}</code>",
        f"<i>{_fmt_at(row.created_at)}</i>",
        "",
        "<b>Где</b>",
    ]
    if row.handler:
        lines.append(f"· handler · <code>{_esc(row.handler)}</code>")
    trig = _trigger_line(row)
    if trig:
        lines.append(f"· триггер · {trig}")
    if row.user_id is not None:
        label = user_name or f"#{row.user_id}"
        lines.append(f"· user · {_esc(label)} <code>#{int(row.user_id)}</code>")
    elif row.telegram_id is not None:
        lines.append(f"· tg · <code>{int(row.telegram_id)}</code>")
    if row.chat_id is not None:
        lines.append(f"· chat · <code>{int(row.chat_id)}</code>")

    lines.extend(["", "<b>Что</b>"])
    msg = (row.message or "").strip() or "—"
    lines.append(_esc(msg[:400]))

    tb = (row.traceback or "").strip()
    if tb:
        # Keep last frames — usually the useful part.
        tail = tb if len(tb) <= 900 else "…\n" + tb[-900:]
        lines.extend(["", "<b>Trace</b>", f"<pre>{_esc(tail)}</pre>"])

    lines.extend(
        [
            "",
            "<i>Это вылет хендлера, не NN и не agent run.</i>",
        ]
    )
    return "\n".join(lines)
