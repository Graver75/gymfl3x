"""User bug reports: create, list, detail, close, admin ping."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    GroupChat,
    SessionStatus,
    User,
    UserBugReport,
    WorkoutSession,
)

logger = logging.getLogger("gymflex.bug_reports")

MAX_KEEP = 200
MAX_TITLE = 120
MAX_DESC = 4000
MAX_CONTEXT = 12000


def _clip(s: str | None, n: int) -> str:
    text = (s or "").strip()
    if len(text) <= n:
        return text
    return text[: n - 1] + "…"


async def _prune(session: AsyncSession) -> None:
    total = int(
        (await session.execute(select(func.count()).select_from(UserBugReport))).scalar_one()
        or 0
    )
    if total <= MAX_KEEP:
        return
    cut = total - MAX_KEEP
    oldest_ids = list(
        (
            await session.execute(
                select(UserBugReport.id).order_by(UserBugReport.id.asc()).limit(cut)
            )
        )
        .scalars()
        .all()
    )
    if oldest_ids:
        await session.execute(
            delete(UserBugReport).where(UserBugReport.id.in_(oldest_ids))
        )


async def build_context_snapshot(
    session: AsyncSession,
    *,
    user: User,
    kind: str,
    chat_id: int | None,
    recent_screen: list[dict[str, Any]] | None = None,
    question: str | None = None,
    history: list[dict[str, str]] | None = None,
    group_chat_db_id: int | None = None,
) -> dict[str, Any]:
    """Best-effort circumstance dump — never raises."""
    ctx: dict[str, Any] = {
        "kind": kind,
        "chat_id": chat_id,
        "display_name": user.display_name,
        "short_code": user.short_code,
        "active_crew_id": user.active_crew_id,
        "question": _clip(question, 500) or None,
    }
    try:
        active = (
            await session.execute(
                select(WorkoutSession.id)
                .where(
                    WorkoutSession.user_id == user.id,
                    WorkoutSession.status == SessionStatus.active,
                )
                .order_by(desc(WorkoutSession.id))
                .limit(1)
            )
        ).scalar_one_or_none()
        if active is not None:
            ctx["active_session_id"] = int(active)
    except Exception:
        logger.debug("bug context session lookup failed", exc_info=True)

    if group_chat_db_id is not None:
        ctx["group_chat_db_id"] = int(group_chat_db_id)
        try:
            g = await session.get(GroupChat, int(group_chat_db_id))
            if g is not None:
                ctx["group_title"] = g.title
        except Exception:
            pass

    if recent_screen:
        ctx["recent_screen"] = recent_screen[:4]
    if history:
        slim_hist = []
        for turn in history[-6:]:
            if not isinstance(turn, dict):
                continue
            slim_hist.append(
                {
                    "role": turn.get("role"),
                    "content": _clip(str(turn.get("content") or ""), 240),
                }
            )
        if slim_hist:
            ctx["dialog_tail"] = slim_hist
    return ctx


async def create_bug_report(
    session: AsyncSession,
    *,
    user: User,
    description: str,
    title: str | None = None,
    kind: str = "chat",
    chat_id: int | None = None,
    crew_id: int | None = None,
    group_chat_db_id: int | None = None,
    context: dict[str, Any] | None = None,
) -> UserBugReport:
    desc = _clip(description, MAX_DESC)
    if not desc:
        raise ValueError("empty description")
    tit = _clip(title or desc.split("\n", 1)[0], MAX_TITLE) or "баг"
    ctx_raw = json.dumps(context or {}, ensure_ascii=False, default=str)
    if len(ctx_raw) > MAX_CONTEXT:
        ctx_raw = ctx_raw[: MAX_CONTEXT - 1] + "…"
    row = UserBugReport(
        user_id=int(user.id),
        telegram_id=int(user.telegram_id) if user.telegram_id is not None else None,
        chat_id=int(chat_id) if chat_id is not None else None,
        kind=(kind or "chat")[:16],
        crew_id=int(crew_id) if crew_id is not None else None,
        group_chat_db_id=int(group_chat_db_id) if group_chat_db_id is not None else None,
        title=tit,
        description=desc,
        context_json=ctx_raw,
        status="open",
    )
    session.add(row)
    await session.flush()
    await _prune(session)
    return row


async def list_bug_reports(
    session: AsyncSession,
    *,
    limit: int = 15,
    status: str | None = "open",
) -> tuple[list[UserBugReport], int]:
    lim = max(1, min(int(limit), 40))
    q = select(UserBugReport)
    count_q = select(func.count()).select_from(UserBugReport)
    if status in {"open", "closed"}:
        q = q.where(UserBugReport.status == status)
        count_q = count_q.where(UserBugReport.status == status)
    total = int((await session.execute(count_q)).scalar_one() or 0)
    rows = list(
        (
            await session.execute(q.order_by(desc(UserBugReport.id)).limit(lim))
        )
        .scalars()
        .all()
    )
    return rows, total


async def get_bug_report(session: AsyncSession, report_id: int) -> UserBugReport | None:
    return await session.get(UserBugReport, int(report_id))


async def close_bug_report(
    session: AsyncSession,
    report_id: int,
    *,
    admin_user_id: int,
) -> UserBugReport | None:
    row = await get_bug_report(session, report_id)
    if row is None:
        return None
    if row.status != "closed":
        row.status = "closed"
        row.closed_at = datetime.now(timezone.utc)
        row.closed_by_admin_id = int(admin_user_id)
        await session.flush()
    return row


def row_to_slim(row: UserBugReport) -> dict[str, Any]:
    return {
        "id": int(row.id),
        "user_id": int(row.user_id),
        "telegram_id": row.telegram_id,
        "kind": row.kind,
        "title": row.title,
        "description": _clip(row.description, 160),
        "status": row.status,
        "chat_id": row.chat_id,
        "crew_id": row.crew_id,
        "at": row.created_at.isoformat() if row.created_at else None,
    }


def row_to_detail(row: UserBugReport) -> dict[str, Any]:
    slim = row_to_slim(row)
    slim["description"] = row.description
    slim["group_chat_db_id"] = row.group_chat_db_id
    slim["closed_at"] = row.closed_at.isoformat() if row.closed_at else None
    slim["closed_by_admin_id"] = row.closed_by_admin_id
    ctx: Any = None
    if row.context_json:
        try:
            ctx = json.loads(row.context_json)
        except Exception:
            ctx = row.context_json
    slim["context"] = ctx
    return slim


async def ping_admins_about_bug(
    bot: Any,
    row: UserBugReport,
    *,
    user_name: str,
) -> None:
    """Notify ADMIN_TELEGRAM_IDS; never raises."""
    if bot is None:
        return
    try:
        from app.config import get_settings
        from app import ui_copy as ui

        ids = list(get_settings().admin_telegram_ids or [])
        if not ids:
            return
        preview = _clip(row.description, 180)
        text = (
            f"🐛 <b>Баг #{int(row.id)}</b>\n"
            f"от {ui.esc(user_name)} · <code>{ui.esc(row.kind)}</code>\n"
            f"«{ui.esc(preview)}»\n"
            f"Детали: в админ-чате — "
            f"<code>admin_get_bug_report(id={int(row.id)})</code>"
        )
        for tid in ids:
            try:
                await bot.send_message(int(tid), text)
            except Exception:
                logger.debug("bug ping failed tg=%s", tid, exc_info=True)
    except Exception:
        logger.debug("bug ping setup failed", exc_info=True)
