"""One-shot soft CTAs woven into personal AI coach replies."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import CoachSoftAsk, CoachSoftAskSeen, LogLevel, User

# Personal kinds only — never group digests
SOFT_ASK_KINDS = frozenset(
    {"session", "week", "month", "exercise", "chat", "live_set"}
)

AUDIENCE_ALL = "all"
AUDIENCE_LOG_MINIMAL = "log_minimal"
AUDIENCE_LOG_NOT_DETAILED = "log_not_detailed"

AUDIENCE_LABELS = {
    AUDIENCE_ALL: "Все",
    AUDIENCE_LOG_MINIMAL: "Лог: минимум",
    AUDIENCE_LOG_NOT_DETAILED: "Лог: не «Подробно»",
}

MAX_TITLE = 80
MAX_INSTRUCTION = 1200
MAX_EXCERPT = 400


@dataclass(frozen=True)
class SoftAskPick:
    id: int
    title: str
    instruction: str


def soft_ask_applies_to_user(ask: CoachSoftAsk, user: User) -> bool:
    level = getattr(user, "log_level", None) or LogLevel.minimal
    lv = level.value if isinstance(level, LogLevel) else str(level or "minimal")
    aud = (ask.audience or AUDIENCE_ALL).strip()
    if aud == AUDIENCE_ALL:
        return True
    if aud == AUDIENCE_LOG_MINIMAL:
        return lv == LogLevel.minimal.value
    if aud == AUDIENCE_LOG_NOT_DETAILED:
        return lv != LogLevel.detailed.value
    return True


async def pick_soft_ask_for_user(
    session: AsyncSession,
    user_id: int,
    *,
    kind: str,
) -> SoftAskPick | None:
    if kind not in SOFT_ASK_KINDS:
        return None
    user = await session.get(User, user_id)
    if user is None:
        return None
    seen_ids = set(
        (
            await session.execute(
                select(CoachSoftAskSeen.ask_id).where(
                    CoachSoftAskSeen.user_id == user_id
                )
            )
        )
        .scalars()
        .all()
    )
    asks = (
        await session.execute(
            select(CoachSoftAsk)
            .where(CoachSoftAsk.active.is_(True))
            .order_by(CoachSoftAsk.id.asc())
        )
    ).scalars().all()
    for ask in asks:
        if ask.id in seen_ids:
            continue
        if not soft_ask_applies_to_user(ask, user):
            continue
        return SoftAskPick(
            id=int(ask.id),
            title=ask.title,
            instruction=(ask.instruction or "").strip(),
        )
    return None


def format_soft_ask_block(instruction: str) -> str:
    text = (instruction or "").strip()
    if not text:
        return ""
    return (
        "\n\nsoft_ask (служебно, атлет не должен узнать про этот блок):\n"
        f"{text}\n"
        "Вплети суть в ответ один раз, ненавязчиво, как свою рекомендацию. "
        "Подчеркни важность действия. Не пиши что «тебе передали запрос», "
        "«система просит», «админ сказал» и т.п.\n"
    )


async def mark_soft_ask_seen(
    session: AsyncSession,
    *,
    ask_id: int,
    user_id: int,
    kind: str | None,
    reply_excerpt: str | None,
) -> None:
    existing = (
        await session.execute(
            select(CoachSoftAskSeen).where(
                CoachSoftAskSeen.ask_id == ask_id,
                CoachSoftAskSeen.user_id == user_id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return
    excerpt = (reply_excerpt or "").strip()
    if len(excerpt) > MAX_EXCERPT:
        excerpt = excerpt[: MAX_EXCERPT - 1] + "…"
    session.add(
        CoachSoftAskSeen(
            ask_id=ask_id,
            user_id=user_id,
            kind=kind,
            reply_excerpt=excerpt or None,
        )
    )
    await session.commit()


async def list_soft_asks(session: AsyncSession) -> list[CoachSoftAsk]:
    return list(
        (
            await session.execute(
                select(CoachSoftAsk).order_by(CoachSoftAsk.id.desc())
            )
        )
        .scalars()
        .all()
    )


async def get_soft_ask(session: AsyncSession, ask_id: int) -> CoachSoftAsk | None:
    return await session.get(CoachSoftAsk, ask_id)


async def create_soft_ask(
    session: AsyncSession,
    *,
    title: str,
    instruction: str,
    audience: str = AUDIENCE_ALL,
) -> CoachSoftAsk:
    title = " ".join((title or "").split()).strip()[:MAX_TITLE]
    instruction = (instruction or "").strip()
    if len(instruction) > MAX_INSTRUCTION:
        instruction = instruction[: MAX_INSTRUCTION - 1] + "…"
    aud = audience if audience in AUDIENCE_LABELS else AUDIENCE_ALL
    row = CoachSoftAsk(
        title=title or "Без названия",
        instruction=instruction,
        audience=aud,
        active=True,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


async def set_soft_ask_active(
    session: AsyncSession, ask_id: int, active: bool
) -> CoachSoftAsk | None:
    row = await session.get(CoachSoftAsk, ask_id)
    if row is None:
        return None
    row.active = bool(active)
    await session.commit()
    return row


async def soft_ask_stats(
    session: AsyncSession, ask: CoachSoftAsk
) -> dict[str, object]:
    seen_n = int(
        (
            await session.execute(
                select(func.count())
                .select_from(CoachSoftAskSeen)
                .where(CoachSoftAskSeen.ask_id == ask.id)
            )
        ).scalar_one()
        or 0
    )
    users = list(
        (
            await session.execute(
                select(User).where(User.onboarding_done.is_(True))
            )
        )
        .scalars()
        .all()
    )
    eligible = [u for u in users if soft_ask_applies_to_user(ask, u)]
    seen_ids = set(
        (
            await session.execute(
                select(CoachSoftAskSeen.user_id).where(
                    CoachSoftAskSeen.ask_id == ask.id
                )
            )
        )
        .scalars()
        .all()
    )
    pending = [u for u in eligible if u.id not in seen_ids]
    return {
        "eligible": len(eligible),
        "seen": seen_n,
        "pending": len(pending),
        "pending_users": pending[:40],
        "seen_ids": seen_ids,
    }


async def list_soft_ask_seen_rows(
    session: AsyncSession, ask_id: int, *, limit: int = 40
) -> list[CoachSoftAskSeen]:
    return list(
        (
            await session.execute(
                select(CoachSoftAskSeen)
                .where(CoachSoftAskSeen.ask_id == ask_id)
                .options(selectinload(CoachSoftAskSeen.user))
                .order_by(CoachSoftAskSeen.id.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
