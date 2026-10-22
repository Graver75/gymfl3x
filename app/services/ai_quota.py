"""Per-user / per-crew AI quota (Tokenn quota units, calendar month)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import AppSetting, CoachUsageLog, Crew, CrewKind, GroupChat, User
from app.db.session import SessionLocal

logger = logging.getLogger("gymflex.ai_quota")

GROUP_QUOTA_KINDS = frozenset(
    {"session_group", "week_group", "chat_group", "article"}
)

SETTING_ENABLED = "ai_quota_enabled"
SETTING_DEFAULT_SOLO = "ai_quota_default_solo"
SETTING_DEFAULT_CREW = "ai_quota_default_crew"

DEFAULT_SOLO = 2_000_000
DEFAULT_CREW = 5_000_000

ScopeKind = Literal["user", "crew"]


@dataclass(frozen=True)
class QuotaScope:
    kind: ScopeKind
    id: int


@dataclass(frozen=True)
class QuotaSnapshot:
    scope: QuotaScope
    enabled: bool
    limit: int
    pack: int
    used: int
    remaining: int
    month: str
    override: int | None


def billable_units(row: CoachUsageLog | dict[str, Any]) -> int:
    if isinstance(row, dict):
        q = int(row.get("quota_cost") or 0)
        if q > 0:
            return q
        return int(row.get("prompt_tokens") or 0) + int(row.get("output_tokens") or 0)
    q = int(row.quota_cost or 0)
    if q > 0:
        return q
    return int(row.prompt_tokens or 0) + int(row.output_tokens or 0)


def month_bounds(tz_name: str | None = None) -> tuple[datetime, datetime, str]:
    """Inclusive start, exclusive end (UTC-aware), and YYYY-MM key in local tz."""
    settings = get_settings()
    tz = ZoneInfo(tz_name or settings.timezone)
    now_local = datetime.now(tz)
    start_local = now_local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if start_local.month == 12:
        end_local = start_local.replace(year=start_local.year + 1, month=1)
    else:
        end_local = start_local.replace(month=start_local.month + 1)
    key = f"{start_local.year:04d}-{start_local.month:02d}"
    return start_local.astimezone(ZoneInfo("UTC")), end_local.astimezone(
        ZoneInfo("UTC")
    ), key


async def _get_setting(session: AsyncSession, key: str) -> str | None:
    row = await session.get(AppSetting, key)
    if row and (row.value or "").strip():
        return row.value.strip()
    return None


async def _set_setting(session: AsyncSession, key: str, value: str) -> None:
    row = await session.get(AppSetting, key)
    if row is None:
        session.add(AppSetting(key=key, value=value))
    else:
        row.value = value


async def ensure_quota_settings(session: AsyncSession) -> None:
    if await _get_setting(session, SETTING_ENABLED) is None:
        await _set_setting(session, SETTING_ENABLED, "1")
    if await _get_setting(session, SETTING_DEFAULT_SOLO) is None:
        await _set_setting(session, SETTING_DEFAULT_SOLO, str(DEFAULT_SOLO))
    if await _get_setting(session, SETTING_DEFAULT_CREW) is None:
        await _set_setting(session, SETTING_DEFAULT_CREW, str(DEFAULT_CREW))
    await session.commit()
    try:
        await backfill_group_crew_ids(session)
    except Exception:
        logger.exception("group crew_id backfill failed")


async def is_quota_enforced(session: AsyncSession) -> bool:
    v = await _get_setting(session, SETTING_ENABLED)
    if v is None:
        return True
    return v not in {"0", "false", "off", "no"}


async def set_quota_enforced(session: AsyncSession, on: bool) -> None:
    await _set_setting(session, SETTING_ENABLED, "1" if on else "0")
    await session.commit()


async def get_default_solo(session: AsyncSession) -> int:
    raw = await _get_setting(session, SETTING_DEFAULT_SOLO)
    try:
        return max(0, int(raw)) if raw else DEFAULT_SOLO
    except ValueError:
        return DEFAULT_SOLO


async def get_default_crew(session: AsyncSession) -> int:
    raw = await _get_setting(session, SETTING_DEFAULT_CREW)
    try:
        return max(0, int(raw)) if raw else DEFAULT_CREW
    except ValueError:
        return DEFAULT_CREW


async def set_default_solo(session: AsyncSession, value: int) -> int:
    v = max(0, int(value))
    await _set_setting(session, SETTING_DEFAULT_SOLO, str(v))
    await session.commit()
    return v


async def set_default_crew(session: AsyncSession, value: int) -> int:
    v = max(0, int(value))
    await _set_setting(session, SETTING_DEFAULT_CREW, str(v))
    await session.commit()
    return v


async def resolve_scope(
    session: AsyncSession,
    *,
    kind: str | None,
    user_id: int | None = None,
    group_chat_id: int | None = None,
    crew_id: int | None = None,
) -> QuotaScope | None:
    k = (kind or "").strip()
    if k in GROUP_QUOTA_KINDS:
        cid = crew_id
        if cid is None and group_chat_id is not None:
            cid = await resolve_crew_id_for_group(session, group_chat_id)
        if cid is not None:
            return QuotaScope("crew", int(cid))
        return None
    if user_id is not None:
        return QuotaScope("user", int(user_id))
    return None


async def used_this_month(
    session: AsyncSession, scope: QuotaScope, *, start: datetime | None = None
) -> int:
    start_utc, end_utc, _ = month_bounds()
    if start is not None:
        start_utc = start
    # Prefer quota_cost when >0 else tokens
    units = case(
        (CoachUsageLog.quota_cost > 0, CoachUsageLog.quota_cost),
        else_=(CoachUsageLog.prompt_tokens + CoachUsageLog.output_tokens),
    )
    q = select(func.coalesce(func.sum(units), 0)).where(
        CoachUsageLog.status == "ok",
        CoachUsageLog.created_at >= start_utc,
        CoachUsageLog.created_at < end_utc,
    )
    if scope.kind == "user":
        # Personal only — never bill group kinds to the user (incl. legacy
        # rows where crew_id was not yet written).
        q = q.where(
            CoachUsageLog.user_id == scope.id,
            ~CoachUsageLog.kind.in_(list(GROUP_QUOTA_KINDS)),
        )
    else:
        q = q.where(CoachUsageLog.crew_id == scope.id)
    return int((await session.execute(q)).scalar_one() or 0)


async def snapshot_for(
    session: AsyncSession, scope: QuotaScope
) -> QuotaSnapshot:
    enabled = await is_quota_enforced(session)
    _, _, month = month_bounds()
    override: int | None = None
    pack = 0
    if scope.kind == "user":
        u = await session.get(User, scope.id)
        if u is None:
            limit = await get_default_solo(session)
        else:
            override = u.ai_quota_month
            pack = int(u.ai_quota_pack or 0)
            limit = (
                int(override)
                if override is not None
                else await get_default_solo(session)
            )
    else:
        c = await session.get(Crew, scope.id)
        if c is None:
            limit = await get_default_crew(session)
        else:
            override = c.ai_quota_month
            pack = int(c.ai_quota_pack or 0)
            limit = (
                int(override)
                if override is not None
                else await get_default_crew(session)
            )
    used = await used_this_month(session, scope)
    ceiling = max(0, int(limit)) + max(0, int(pack))
    remaining = max(0, ceiling - used)
    return QuotaSnapshot(
        scope=scope,
        enabled=enabled,
        limit=max(0, int(limit)),
        pack=max(0, int(pack)),
        used=used,
        remaining=remaining,
        month=month,
        override=override,
    )


async def check_quota(
    session: AsyncSession | None = None,
    *,
    kind: str | None,
    user_id: int | None = None,
    group_chat_id: int | None = None,
    crew_id: int | None = None,
) -> tuple[bool, str | None, QuotaSnapshot | None]:
    """Return (ok, reason, snapshot). reason=ai_quota when blocked."""

    async def _run(s: AsyncSession) -> tuple[bool, str | None, QuotaSnapshot | None]:
        if not await is_quota_enforced(s):
            return True, None, None
        scope = await resolve_scope(
            s,
            kind=kind,
            user_id=user_id,
            group_chat_id=group_chat_id,
            crew_id=crew_id,
        )
        if scope is None:
            return True, None, None
        snap = await snapshot_for(s, scope)
        if snap.remaining <= 0:
            return False, "ai_quota", snap
        return True, None, snap

    if session is not None:
        return await _run(session)
    async with SessionLocal() as s:
        return await _run(s)


async def set_month_limit(
    session: AsyncSession,
    scope: QuotaScope,
    value: int | None,
) -> QuotaSnapshot:
    if scope.kind == "user":
        u = await session.get(User, scope.id)
        if u is None:
            raise ValueError("user not found")
        u.ai_quota_month = None if value is None else max(0, int(value))
    else:
        c = await session.get(Crew, scope.id)
        if c is None:
            raise ValueError("crew not found")
        c.ai_quota_month = None if value is None else max(0, int(value))
    await session.commit()
    return await snapshot_for(session, scope)


async def grant_pack(
    session: AsyncSession,
    scope: QuotaScope,
    amount: int,
    *,
    reason: str | None = None,
) -> QuotaSnapshot:
    n = int(amount)
    if n == 0:
        return await snapshot_for(session, scope)
    if scope.kind == "user":
        u = await session.get(User, scope.id)
        if u is None:
            raise ValueError("user not found")
        u.ai_quota_pack = max(0, int(u.ai_quota_pack or 0) + n)
    else:
        c = await session.get(Crew, scope.id)
        if c is None:
            raise ValueError("crew not found")
        c.ai_quota_pack = max(0, int(c.ai_quota_pack or 0) + n)
    await session.commit()
    if reason:
        logger.info(
            "quota grant %s:%s %+d (%s)", scope.kind, scope.id, n, reason[:80]
        )
    return await snapshot_for(session, scope)


async def resolve_crew_id_for_group(
    session: AsyncSession, group_chat_id: int | None
) -> int | None:
    from app.db.models import CrewChat, GroupChat
    from app.services.crew import crew_for_group_chat

    if group_chat_id is not None:
        group = await session.get(GroupChat, int(group_chat_id))
        if group is not None:
            crew = await crew_for_group_chat(session, group)
            if crew is not None and crew.kind == CrewKind.group:
                return int(crew.id)
    # Single group-crew fallback (typical one-chat bot)
    link = (
        await session.execute(select(CrewChat).limit(2))
    ).scalars().all()
    if len(link) == 1:
        c = await session.get(Crew, int(link[0].crew_id))
        if c is not None and c.kind == CrewKind.group:
            return int(c.id)
    return None


async def backfill_group_crew_ids(session: AsyncSession) -> int:
    """Attribute legacy GROUP_QUOTA_KINDS rows (crew_id NULL) to the group crew.

    Usage logs have no group_chat_id column; with a single crew↔chat link we
    assign that crew. Multi-chat bots skip (would be ambiguous).
    """
    from app.db.models import CrewChat

    links = (await session.execute(select(CrewChat))).scalars().all()
    if len(links) != 1:
        return 0
    default_crew = int(links[0].crew_id)
    rows = (
        await session.execute(
            select(CoachUsageLog).where(
                CoachUsageLog.crew_id.is_(None),
                CoachUsageLog.kind.in_(list(GROUP_QUOTA_KINDS)),
            )
        )
    ).scalars().all()
    if not rows:
        return 0
    for row in rows:
        row.crew_id = default_crew
    await session.commit()
    logger.info(
        "backfill crew_id on %s group usage rows → crew#%s",
        len(rows),
        default_crew,
    )
    return len(rows)


async def top_burned_this_month(
    session: AsyncSession, *, limit: int = 8
) -> dict[str, list[dict[str, Any]]]:
    """Top users and crews by billable units this month."""
    start_utc, end_utc, month = month_bounds()
    units = case(
        (CoachUsageLog.quota_cost > 0, CoachUsageLog.quota_cost),
        else_=(CoachUsageLog.prompt_tokens + CoachUsageLog.output_tokens),
    )
    # users (personal)
    uq = (
        select(
            CoachUsageLog.user_id,
            func.coalesce(func.sum(units), 0).label("used"),
        )
        .where(
            CoachUsageLog.status == "ok",
            CoachUsageLog.user_id.is_not(None),
            CoachUsageLog.created_at >= start_utc,
            CoachUsageLog.created_at < end_utc,
            ~CoachUsageLog.kind.in_(list(GROUP_QUOTA_KINDS)),
        )
        .group_by(CoachUsageLog.user_id)
        .order_by(func.sum(units).desc())
        .limit(limit)
    )
    users_out: list[dict[str, Any]] = []
    for uid, used in (await session.execute(uq)).all():
        if uid is None:
            continue
        u = await session.get(User, int(uid))
        users_out.append(
            {
                "user_id": int(uid),
                "name": (u.display_name if u else None) or f"#{uid}",
                "used": int(used or 0),
                "month": month,
            }
        )
    cq = (
        select(
            CoachUsageLog.crew_id,
            func.coalesce(func.sum(units), 0).label("used"),
        )
        .where(
            CoachUsageLog.status == "ok",
            CoachUsageLog.crew_id.is_not(None),
            CoachUsageLog.created_at >= start_utc,
            CoachUsageLog.created_at < end_utc,
        )
        .group_by(CoachUsageLog.crew_id)
        .order_by(func.sum(units).desc())
        .limit(limit)
    )
    crews_out: list[dict[str, Any]] = []
    for cid, used in (await session.execute(cq)).all():
        if cid is None:
            continue
        c = await session.get(Crew, int(cid))
        crews_out.append(
            {
                "crew_id": int(cid),
                "name": (c.name if c else None) or f"crew#{cid}",
                "used": int(used or 0),
                "month": month,
            }
        )
    return {"users": users_out, "crews": crews_out, "month": month}


def format_quota_short(snap: QuotaSnapshot) -> str:
    return (
        f"{snap.scope.kind}:{snap.scope.id} {snap.month} "
        f"used={snap.used} limit={snap.limit}+pack={snap.pack} "
        f"left={snap.remaining}"
    )
