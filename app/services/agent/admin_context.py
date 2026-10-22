"""Wide snapshot for admin AI chat (analysis / ops)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import (
    AgentRun,
    BotErrorLog,
    CoachUsageLog,
    Crew,
    CrewKind,
    ProgramProposal,
    SessionStatus,
    User,
    WorkoutSession,
)
from app.services.nn_client import get_nn_status, status_label


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


async def build_admin_context(session: AsyncSession) -> dict[str, Any]:
    """Fat but bounded overview for the admin agent first message."""
    now = datetime.now(timezone.utc)
    day_ago = now - timedelta(hours=24)
    week_ago = now - timedelta(days=7)

    users_n = int(
        (await session.execute(select(func.count()).select_from(User))).scalar_one()
        or 0
    )
    onboarded_n = int(
        (
            await session.execute(
                select(func.count())
                .select_from(User)
                .where(User.onboarding_done.is_(True))
            )
        ).scalar_one()
        or 0
    )
    crews_n = int(
        (await session.execute(select(func.count()).select_from(Crew))).scalar_one()
        or 0
    )
    group_crews_n = int(
        (
            await session.execute(
                select(func.count())
                .select_from(Crew)
                .where(Crew.kind == CrewKind.group)
            )
        ).scalar_one()
        or 0
    )

    open_props = list(
        (
            await session.execute(
                select(ProgramProposal)
                .options(selectinload(ProgramProposal.crew))
                .where(ProgramProposal.status.in_(("draft", "voting")))
                .order_by(ProgramProposal.id.desc())
                .limit(12)
            )
        )
        .scalars()
        .all()
    )
    open_summary = [
        {
            "id": int(p.id),
            "status": p.status,
            "crew_id": int(p.crew_id),
            "crew": (p.crew.name if p.crew else None),
            "created_at": _iso(p.created_at),
        }
        for p in open_props
    ]

    usage_24h = int(
        (
            await session.execute(
                select(func.count())
                .select_from(CoachUsageLog)
                .where(
                    CoachUsageLog.created_at >= day_ago,
                    CoachUsageLog.status == "ok",
                )
            )
        ).scalar_one()
        or 0
    )
    err_24h = int(
        (
            await session.execute(
                select(func.count())
                .select_from(CoachUsageLog)
                .where(
                    CoachUsageLog.created_at >= day_ago,
                    CoachUsageLog.status.in_(("error", "429")),
                )
            )
        ).scalar_one()
        or 0
    )
    recent_errors = list(
        (
            await session.execute(
                select(CoachUsageLog)
                .where(CoachUsageLog.status.in_(("error", "429")))
                .order_by(desc(CoachUsageLog.id))
                .limit(5)
            )
        )
        .scalars()
        .all()
    )
    agent_fail = list(
        (
            await session.execute(
                select(AgentRun)
                .where(
                    AgentRun.created_at >= week_ago,
                    AgentRun.status != "ok",
                )
                .order_by(desc(AgentRun.id))
                .limit(5)
            )
        )
        .scalars()
        .all()
    )
    bot_err_24h = int(
        (
            await session.execute(
                select(func.count())
                .select_from(BotErrorLog)
                .where(BotErrorLog.created_at >= day_ago)
            )
        ).scalar_one()
        or 0
    )
    recent_bot_errors = list(
        (
            await session.execute(
                select(BotErrorLog)
                .order_by(desc(BotErrorLog.id))
                .limit(5)
            )
        )
        .scalars()
        .all()
    )

    from zoneinfo import ZoneInfo

    from app.config import get_settings
    from app.services.history import list_athletes_missing_today

    try:
        day = datetime.now(ZoneInfo(get_settings().timezone)).date()
    except Exception:
        day = now.date()
    missing = await list_athletes_missing_today(session, day, template_id=None)
    missing_preview = [
        {
            "id": int(u.id),
            "name": u.display_name,
            "code": u.short_code,
        }
        for u in missing[:15]
    ]

    active_sessions = int(
        (
            await session.execute(
                select(func.count())
                .select_from(WorkoutSession)
                .where(WorkoutSession.status == SessionStatus.active)
            )
        ).scalar_one()
        or 0
    )

    try:
        nn = await get_nn_status()
        nn_label = status_label(nn)
    except Exception:
        nn_label = "?"

    return {
        "role": "admin_ops",
        "generated_at": _iso(now),
        "nn_status": nn_label,
        "counts": {
            "users": users_n,
            "onboarded": onboarded_n,
            "crews": crews_n,
            "group_crews": group_crews_n,
            "open_proposals": len(open_summary),
            "missing_today": len(missing),
            "active_sessions": active_sessions,
            "nn_ok_24h": usage_24h,
            "nn_err_24h": err_24h,
            "bot_err_24h": bot_err_24h,
        },
        "open_proposals": open_summary,
        "missing_today": missing_preview,
        "recent_nn_errors": [
            {
                "id": int(r.id),
                "status": r.status,
                "kind": r.kind,
                "user": r.user_label,
                "error": (r.error or "")[:160] or None,
                "at": _iso(r.created_at),
            }
            for r in recent_errors
        ],
        "recent_agent_fails": [
            {
                "id": int(r.id),
                "kind": r.kind,
                "user": r.user_label,
                "status": r.status,
                "error": (r.error or "")[:160] or None,
                "q": (r.question or "")[:120] or None,
            }
            for r in agent_fail
        ],
        "recent_bot_errors": [
            {
                "id": int(r.id),
                "exc_type": r.exc_type,
                "message": (r.message or "")[:160] or None,
                "handler": r.handler,
                "callback_data": r.callback_data,
                "user_id": r.user_id,
                "at": _iso(r.created_at),
            }
            for r in recent_bot_errors
        ],
        "hints": [
            "Сначала вызови нужный admin_* tool — не выдумывай id/цифры.",
            "Поиск человека: admin_find_user(query).",
            "Голосования: admin_list_proposals / admin_get_proposal / "
            "admin_force_vote / admin_cancel_proposal / admin_ping_voters.",
            "Вылеты хендлеров: admin_list_errors / admin_get_error; "
            "удалить — admin_delete_error / admin_clear_errors.",
            "Не трогай API-ключи, массовые рассылки и удаление пользователей.",
        ],
    }
