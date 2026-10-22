"""One-shot AI articles queued onto shared weekday slots for chats/users."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from aiogram import Bot
from sqlalchemy import case, delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app import ui_copy as ui
from app.config import get_settings
from app.data.muscle_groups import parse_muscle_groups
from app.db.models import (
    AppSetting,
    ArticleTopic,
    ArticleTopicChat,
    ArticleTopicUser,
    GroupChat,
    ScheduleDay,
    User,
    WorkoutTemplate,
)
from app.db.session import SessionLocal
from app.services.progression import PHASE_LABELS
from app.services.reminders import WEEKDAY_NAMES
from app.services.users import effective_experience_months

logger = logging.getLogger("gymflex.articles")

KIND = "article"
DEFAULT_HOUR = 17
DEFAULT_WEEKDAYS = "1,3,5"  # Tue / Thu / Sat — global slot calendar
SETTING_WEEKDAYS = "article_slot_weekdays"
SETTING_HOUR = "article_slot_hour"
MAX_TITLE = 100
MAX_BRIEF = 2000
WEEKDAY_SHORT = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
SLOT_LOOKAHEAD_DAYS = 120


def parse_weekdays(raw: str | None) -> list[int]:
    out: list[int] = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            n = int(part)
        except ValueError:
            continue
        if 0 <= n <= 6 and n not in out:
            out.append(n)
    return sorted(out)


def serialize_weekdays(days: list[int]) -> str:
    clean = sorted({d for d in days if 0 <= int(d) <= 6})
    return ",".join(str(d) for d in clean)


def format_weekdays_short(raw: str | None) -> str:
    days = parse_weekdays(raw)
    if not days:
        return "—"
    return "·".join(WEEKDAY_SHORT[d] for d in days)


def format_slot_date(d: date) -> str:
    return f"{WEEKDAY_SHORT[d.weekday()]} {d.strftime('%d.%m')}"


async def get_slot_weekdays(session: AsyncSession) -> list[int]:
    row = await session.get(AppSetting, SETTING_WEEKDAYS)
    raw = (row.value if row else None) or DEFAULT_WEEKDAYS
    return parse_weekdays(raw) or parse_weekdays(DEFAULT_WEEKDAYS)


async def get_slot_hour(session: AsyncSession) -> int:
    row = await session.get(AppSetting, SETTING_HOUR)
    try:
        h = int((row.value if row else None) or DEFAULT_HOUR)
    except (TypeError, ValueError):
        h = DEFAULT_HOUR
    return max(0, min(23, h))


async def set_slot_weekdays(session: AsyncSession, days: list[int]) -> str:
    value = serialize_weekdays(days) or DEFAULT_WEEKDAYS
    row = await session.get(AppSetting, SETTING_WEEKDAYS)
    if row is None:
        session.add(AppSetting(key=SETTING_WEEKDAYS, value=value))
    else:
        row.value = value
    await session.flush()
    return value


async def set_slot_hour(session: AsyncSession, hour: int) -> int:
    h = max(0, min(23, int(hour)))
    row = await session.get(AppSetting, SETTING_HOUR)
    if row is None:
        session.add(AppSetting(key=SETTING_HOUR, value=str(h)))
    else:
        row.value = str(h)
    await session.flush()
    return h


async def toggle_slot_weekday(session: AsyncSession, weekday: int) -> list[int]:
    days = set(await get_slot_weekdays(session))
    wd = int(weekday)
    if 0 <= wd <= 6:
        if wd in days:
            if len(days) <= 1:
                return sorted(days)
            days.discard(wd)
        else:
            days.add(wd)
    await set_slot_weekdays(session, sorted(days))
    return await get_slot_weekdays(session)


def iter_slot_dates(
    weekdays: list[int], *, start: date, limit: int = 24
) -> list[date]:
    if not weekdays:
        return []
    want = set(weekdays)
    out: list[date] = []
    cur = start
    for _ in range(SLOT_LOOKAHEAD_DAYS):
        if cur.weekday() in want:
            out.append(cur)
            if len(out) >= limit:
                break
        cur += timedelta(days=1)
    return out


async def occupied_slot_dates(
    session: AsyncSession, *, exclude_topic_id: int | None = None
) -> set[date]:
    """Dates already taken by pending (not yet sent) topics."""
    q = select(ArticleTopic.scheduled_on).where(
        ArticleTopic.scheduled_on.is_not(None),
        ArticleTopic.last_sent_at.is_(None),
        ArticleTopic.active.is_(True),
    )
    if exclude_topic_id is not None:
        q = q.where(ArticleTopic.id != exclude_topic_id)
    rows = (await session.execute(q)).scalars().all()
    return {d for d in rows if d is not None}


async def next_free_slot(
    session: AsyncSession,
    *,
    start: date | None = None,
    exclude_topic_id: int | None = None,
) -> date | None:
    settings = get_settings()
    tz = ZoneInfo(settings.timezone)
    start = start or datetime.now(tz).date()
    weekdays = await get_slot_weekdays(session)
    taken = await occupied_slot_dates(session, exclude_topic_id=exclude_topic_id)
    for d in iter_slot_dates(weekdays, start=start, limit=40):
        if d not in taken:
            return d
    return None


async def list_slot_choices(
    session: AsyncSession,
    *,
    topic_id: int | None = None,
    start: date | None = None,
    limit: int = 12,
) -> list[tuple[date, bool]]:
    """Upcoming slot dates with occupied flag (True = taken by another topic)."""
    settings = get_settings()
    tz = ZoneInfo(settings.timezone)
    start = start or datetime.now(tz).date()
    weekdays = await get_slot_weekdays(session)
    taken = await occupied_slot_dates(session, exclude_topic_id=topic_id)
    return [(d, d in taken) for d in iter_slot_dates(weekdays, start=start, limit=limit)]


def topic_is_pending(topic: ArticleTopic) -> bool:
    return topic.last_sent_at is None and bool(topic.active)


def topic_schedule_label(topic: ArticleTopic, *, hour: int | None = None) -> str:
    if topic.last_sent_at is not None:
        return "отправлено"
    if topic.scheduled_on is None:
        return "без слота"
    h = hour if hour is not None else int(topic.hour)
    return f"{format_slot_date(topic.scheduled_on)}@{h:02d}"


def topic_is_due(now: datetime, topic: ArticleTopic, *, slot_hour: int) -> bool:
    if not topic.active or topic.last_sent_at is not None:
        return False
    if topic.scheduled_on is None:
        return False
    return topic.scheduled_on == now.date() and now.hour == int(slot_hour)


def recap_kind_for_topic(topic_id: int) -> str:
    return f"article_{int(topic_id)}"[:32]


async def ensure_topic_slots(session: AsyncSession) -> None:
    """Backfill scheduled_on for pending topics missing a slot."""
    pending = list(
        (
            await session.execute(
                select(ArticleTopic)
                .where(
                    ArticleTopic.last_sent_at.is_(None),
                    ArticleTopic.scheduled_on.is_(None),
                )
                .order_by(ArticleTopic.id.asc())
            )
        )
        .scalars()
        .all()
    )
    if not pending:
        return
    settings = get_settings()
    tz = ZoneInfo(settings.timezone)
    start = datetime.now(tz).date()
    for topic in pending:
        d = await next_free_slot(session, start=start, exclude_topic_id=topic.id)
        if d is None:
            break
        topic.scheduled_on = d
        start = d + timedelta(days=1)
    await session.flush()


def _topic_load_options():
    return (
        selectinload(ArticleTopic.chats).selectinload(ArticleTopicChat.group_chat),
        selectinload(ArticleTopic.users).selectinload(ArticleTopicUser.user),
    )


async def list_topics(
    session: AsyncSession, *, active_only: bool = False
) -> list[ArticleTopic]:
    await ensure_topic_slots(session)
    q = (
        select(ArticleTopic)
        .options(*_topic_load_options())
        .order_by(
            case((ArticleTopic.last_sent_at.is_(None), 0), else_=1),
            ArticleTopic.scheduled_on.asc(),
            ArticleTopic.id.asc(),
        )
    )
    if active_only:
        q = q.where(ArticleTopic.active.is_(True))
    return list((await session.execute(q)).scalars().all())


async def get_topic(session: AsyncSession, topic_id: int) -> ArticleTopic | None:
    return (
        await session.execute(
            select(ArticleTopic)
            .where(ArticleTopic.id == topic_id)
            .options(*_topic_load_options())
        )
    ).scalar_one_or_none()


def topic_group_count(topic: ArticleTopic) -> int:
    return len(topic.chats or [])


def topic_user_count(topic: ArticleTopic) -> int:
    return len(topic.users or [])


def topic_dest_count(topic: ArticleTopic) -> int:
    return topic_group_count(topic) + topic_user_count(topic)


def topic_dest_summary(topic: ArticleTopic) -> str:
    g = topic_group_count(topic)
    u = topic_user_count(topic)
    parts: list[str] = []
    if g:
        parts.append(f"{g} гр.")
    if u:
        parts.append(f"{u} чел.")
    return " · ".join(parts) if parts else "нет получателей"

async def create_topic(
    session: AsyncSession,
    *,
    title: str,
    brief: str = "",
    scheduled_on: date | None = None,
) -> ArticleTopic:
    hour = await get_slot_hour(session)
    slot = scheduled_on
    if slot is None:
        slot = await next_free_slot(session)
    topic = ArticleTopic(
        title=(title or "").strip()[:MAX_TITLE] or "Без названия",
        brief=(brief or "").strip()[:MAX_BRIEF],
        active=True,
        hour=hour,
        weekdays=serialize_weekdays(await get_slot_weekdays(session)),
        scheduled_on=slot,
    )
    session.add(topic)
    await session.flush()
    return topic


async def update_topic_fields(
    session: AsyncSession,
    topic: ArticleTopic,
    *,
    title: str | None = None,
    brief: str | None = None,
    scheduled_on: date | None = None,
    clear_schedule: bool = False,
    active: bool | None = None,
) -> ArticleTopic:
    if title is not None:
        topic.title = (title or "").strip()[:MAX_TITLE] or topic.title
    if brief is not None:
        topic.brief = (brief or "").strip()[:MAX_BRIEF]
    if clear_schedule:
        topic.scheduled_on = None
    elif scheduled_on is not None:
        topic.scheduled_on = scheduled_on
    if active is not None:
        topic.active = bool(active)
    await session.flush()
    return topic


async def delete_topic(session: AsyncSession, topic: ArticleTopic) -> None:
    await session.delete(topic)
    await session.flush()


async def set_topic_chats(
    session: AsyncSession, topic: ArticleTopic, group_chat_ids: list[int]
) -> ArticleTopic:
    want = {int(x) for x in group_chat_ids}
    await session.execute(
        delete(ArticleTopicChat).where(ArticleTopicChat.topic_id == topic.id)
    )
    for gid in sorted(want):
        g = await session.get(GroupChat, gid)
        if g is None:
            continue
        session.add(ArticleTopicChat(topic_id=topic.id, group_chat_id=gid))
    await session.flush()
    return await get_topic(session, topic.id) or topic


async def toggle_topic_chat(
    session: AsyncSession, topic: ArticleTopic, group_chat_id: int
) -> ArticleTopic:
    current = {ln.group_chat_id for ln in (topic.chats or [])}
    gid = int(group_chat_id)
    if gid in current:
        current.discard(gid)
    else:
        current.add(gid)
    return await set_topic_chats(session, topic, list(current))


async def set_topic_users(
    session: AsyncSession, topic: ArticleTopic, user_ids: list[int]
) -> ArticleTopic:
    want = {int(x) for x in user_ids}
    await session.execute(
        delete(ArticleTopicUser).where(ArticleTopicUser.topic_id == topic.id)
    )
    for uid in sorted(want):
        u = await session.get(User, uid)
        if u is None:
            continue
        session.add(ArticleTopicUser(topic_id=topic.id, user_id=uid))
    await session.flush()
    return await get_topic(session, topic.id) or topic


async def toggle_topic_user(
    session: AsyncSession, topic: ArticleTopic, user_id: int
) -> ArticleTopic:
    current = {ln.user_id for ln in (topic.users or [])}
    uid = int(user_id)
    if uid in current:
        current.discard(uid)
    else:
        current.add(uid)
    return await set_topic_users(session, topic, list(current))


async def list_article_users(session: AsyncSession) -> list[User]:
    """Onboarded users available as personal DM destinations."""
    return list(
        (
            await session.execute(
                select(User)
                .where(User.onboarding_done.is_(True))
                .order_by(User.display_name.asc(), User.id.asc())
            )
        )
        .scalars()
        .all()
    )


async def assign_topic_slot(
    session: AsyncSession, topic: ArticleTopic, day: date
) -> ArticleTopic:
    """Move topic onto a calendar slot day (must be a configured weekday)."""
    weekdays = await get_slot_weekdays(session)
    if day.weekday() not in weekdays:
        raise ValueError("День не в расписании слотов")
    taken = await occupied_slot_dates(session, exclude_topic_id=topic.id)
    if day in taken:
        raise ValueError("Слот уже занят другой темой")
    if topic.last_sent_at is not None:
        raise ValueError("Уже отправлена")
    topic.scheduled_on = day
    topic.hour = await get_slot_hour(session)
    await session.flush()
    return topic


def _audience_row(user: User) -> dict[str, Any]:
    phase = getattr(user, "phase", None)
    phase_s = None
    if phase is not None:
        try:
            phase_s = PHASE_LABELS.get(phase) or str(
                getattr(phase, "value", phase)
            )
        except Exception:
            phase_s = str(getattr(phase, "value", phase))
    return {
        "name": user.display_name,
        "code": user.short_code,
        "age": user.age,
        "sex": user.sex,
        "bw": user.body_weight,
        "height_cm": user.height_cm,
        "experience_months": effective_experience_months(user),
        "phase": phase_s,
    }


async def _program_for_crew(
    session: AsyncSession, crew_id: int
) -> dict[str, Any]:
    sched_q = (
        select(ScheduleDay)
        .where(ScheduleDay.crew_id == crew_id)
        .options(selectinload(ScheduleDay.template))
    )
    tpl_q = (
        select(WorkoutTemplate)
        .where(WorkoutTemplate.crew_id == crew_id)
        .options(selectinload(WorkoutTemplate.exercises))
    )
    schedule_rows = list((await session.execute(sched_q)).scalars().all())
    by_wd = {s.weekday: s for s in schedule_rows}
    schedule: list[dict[str, Any]] = []
    for wd in range(7):
        s = by_wd.get(wd)
        tpl = s.template if s else None
        if tpl:
            schedule.append(
                {
                    "wd": wd,
                    "day": WEEKDAY_NAMES[wd],
                    "tpl": tpl.name,
                    "tag": tpl.hashtag,
                }
            )
        else:
            schedule.append({"wd": wd, "day": WEEKDAY_NAMES[wd], "rest": True})

    templates_db = list((await session.execute(tpl_q)).scalars().all())
    templates: list[dict[str, Any]] = []
    for tpl in templates_db:
        exercises = []
        for ex in sorted(tpl.exercises or [], key=lambda e: e.position):
            mg = parse_muscle_groups(ex.muscle_groups)
            exercises.append(
                {
                    "pos": ex.position,
                    "ex": ex.name,
                    "m": ex.machine_name,
                    "mg": mg or None,
                    "ss": ex.superset_pair_key,
                    "bw": bool(ex.bodyweight),
                    "sets": ex.target_sets,
                    "rmin": ex.target_reps_min,
                    "rmax": ex.target_reps_max,
                    "step": ex.weight_step,
                }
            )
        templates.append(
            {
                "name": tpl.name,
                "tag": tpl.hashtag,
                "exercises": exercises,
            }
        )
    return {"schedule": schedule, "templates": templates}


async def _audience_members(
    session: AsyncSession, member_ids: list[int]
) -> list[User]:
    if not member_ids:
        return []
    return list(
        (
            await session.execute(
                select(User).where(
                    User.id.in_(member_ids),
                    User.onboarding_done.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )


def _topic_meta(topic: ArticleTopic) -> dict[str, Any]:
    return {
        "kind": KIND,
        "title": topic.title,
        "brief": topic.brief or "",
        "scheduled_on": topic.scheduled_on.isoformat()
        if topic.scheduled_on
        else None,
    }


async def build_article_payload_for_group(
    session: AsyncSession, topic: ArticleTopic, group: GroupChat
) -> dict[str, Any]:
    """One group only — its crew program + members. No other crews/solos."""
    from app.services.crew import crew_for_group_chat, crew_member_user_ids

    chats_out = [{"title": group.title or str(group.chat_id), "id": group.id}]
    audience: list[dict[str, Any]] = []
    program: Any = {}
    crew = await crew_for_group_chat(session, group)
    if crew is not None:
        prog = await _program_for_crew(session, crew.id)
        program = {"crew": crew.name, **prog}
        members = await _audience_members(
            session, await crew_member_user_ids(session, crew.id)
        )
        audience = [_audience_row(u) for u in members]
    return {
        **_topic_meta(topic),
        "scope": "group",
        "chats": chats_out,
        "users": [],
        "audience": audience,
        "program": program,
    }


async def build_article_payload_for_user(
    session: AsyncSession, topic: ArticleTopic, user: User
) -> dict[str, Any]:
    """One solo DM only — that user + their own crew. No foreign groups."""
    users_out = [
        {"name": user.display_name, "code": user.short_code, "id": user.id}
    ]
    audience = [_audience_row(user)]
    program: Any = {}
    if user.active_crew_id:
        prog = await _program_for_crew(session, user.active_crew_id)
        program = {"crew_id": user.active_crew_id, **prog}
    return {
        **_topic_meta(topic),
        "scope": "user",
        "chats": [],
        "users": users_out,
        "audience": audience,
        "program": program,
    }


async def generate_article_from_payload(
    session: AsyncSession,
    topic: ArticleTopic,
    payload: dict[str, Any],
    *,
    user_label: str = "article",
) -> str | None:
    from app.services.nn_client import NnStatus, get_nn_status, request_coach

    if await get_nn_status() != NnStatus.online:
        return None
    if not payload.get("chats") and not payload.get("users"):
        return None
    gcid = None
    chats = payload.get("chats") or []
    if isinstance(chats, list) and chats:
        raw = chats[0].get("group_chat_id") or chats[0].get("id")
        try:
            gcid = int(raw) if raw is not None else None
        except (TypeError, ValueError):
            gcid = None
    return await request_coach(
        kind=KIND,
        athlete=payload,
        focus={"topic_id": topic.id, "scope": payload.get("scope")},
        history=[],
        user_id=None,
        user_label=user_label,
        group_chat_id=gcid,
    )


async def _already_sent(
    session: AsyncSession, chat_id: int, day: date, kind: str
) -> bool:
    from app.services.reminders import _already_sent as rem_already

    return await rem_already(session, chat_id, day, kind)


async def _mark_sent(
    session: AsyncSession, chat_id: int, day: date, kind: str
) -> None:
    from app.services.reminders import _mark_sent as rem_mark

    await rem_mark(session, chat_id, day, kind)


def _active_group_links(
    topic: ArticleTopic, *, only_group_chat_id: int | None = None
) -> list[ArticleTopicChat]:
    links = [
        ln
        for ln in (topic.chats or [])
        if ln.group_chat is not None and ln.group_chat.active
    ]
    if only_group_chat_id is not None:
        links = [ln for ln in links if ln.group_chat_id == only_group_chat_id]
    return links


def _active_user_links(
    topic: ArticleTopic, *, only_user_id: int | None = None
) -> list[ArticleTopicUser]:
    links = [
        ln
        for ln in (topic.users or [])
        if ln.user is not None and ln.user.onboarding_done and ln.user.telegram_id
    ]
    if only_user_id is not None:
        links = [ln for ln in links if ln.user_id == only_user_id]
    return links


async def _render_article_body(
    session: AsyncSession,
    topic: ArticleTopic,
    payload: dict[str, Any],
    *,
    cache: dict[str, str],
    cache_key: str,
    user_label: str,
) -> str | None:
    if cache_key in cache:
        return cache[cache_key]
    raw = await generate_article_from_payload(
        session, topic, payload, user_label=user_label
    )
    if not raw or not raw.strip():
        return None
    body = ui.article_html(raw.strip())
    cache[cache_key] = body
    return body


async def post_article(
    bot: Bot,
    topic_id: int,
    *,
    force: bool = False,
    only_group_chat_id: int | None = None,
    only_user_id: int | None = None,
    override_chat_id: int | None = None,
    override_label: str | None = None,
) -> str:
    """Generate per recipient scope and post.

    Each group gets only its crew JSON; each solo user — only their own.
    ``last_sent_at`` is set only when at least one *intended* recipient actually
    received the message (no divert / no «мне в личку» preview).
    """
    from app.services.broadcast_admin import send_with_divert
    from app.services.timeutil import utc_now

    settings = get_settings()
    tz = ZoneInfo(settings.timezone)
    now = datetime.now(tz)
    today = now.date()

    async with SessionLocal() as session:
        topic = await get_topic(session, topic_id)
        if topic is None:
            return "Тема не найдена"
        if not force and not topic.active:
            return "Тема выключена"
        if not force and topic.last_sent_at is not None:
            return f"Уже отправлена: {topic.title}"
        if not force:
            slot_hour = await get_slot_hour(session)
            if not topic_is_due(now, topic, slot_hour=slot_hour):
                when = topic_schedule_label(topic, hour=slot_hour)
                return f"Не сегодня ({when})"

        group_links = _active_group_links(
            topic, only_group_chat_id=only_group_chat_id
        )
        user_links = _active_user_links(topic, only_user_id=only_user_id)
        if only_group_chat_id is not None and only_user_id is None:
            user_links = []
        if only_user_id is not None and only_group_chat_id is None:
            group_links = []

        if not group_links and not user_links and override_chat_id is None:
            return "Нет привязанных получателей"

        kind = recap_kind_for_topic(topic.id)
        if not force and (group_links or user_links):
            if group_links:
                anchor = group_links[0].group_chat.chat_id
            else:
                anchor = int(user_links[0].user.telegram_id)
            if await _already_sent(session, anchor, today, kind):
                return f"Уже отправляли сегодня: {topic.title}"

        if override_chat_id is not None:
            if not group_links and not user_links:
                await session.commit()
                return "Нет получателей для превью"
            preview_n = 0
            gen_cache: dict[str, str] = {}
            targets: list[tuple[str, dict[str, Any], str]] = []
            for ln in group_links:
                g = ln.group_chat
                assert g is not None
                payload = await build_article_payload_for_group(session, topic, g)
                targets.append(
                    (f"группа · {g.title or g.chat_id}", payload, f"group:{g.id}")
                )
            for ln in user_links:
                u = ln.user
                assert u is not None
                payload = await build_article_payload_for_user(session, topic, u)
                targets.append(
                    (
                        f"личка · {u.display_name} ({u.short_code})",
                        payload,
                        f"user:{u.id}",
                    )
                )
            for label, payload, ckey in targets:
                body = await _render_article_body(
                    session,
                    topic,
                    payload,
                    cache=gen_cache,
                    cache_key=ckey,
                    user_label=f"article:{ckey}",
                )
                if not body:
                    continue
                text = f"<b>Превью · {ui.esc(label)}</b>\n\n{body}"
                await send_with_divert(
                    bot,
                    session,
                    intended_chat_id=override_chat_id,
                    intended_label=override_label or "override",
                    text=text,
                    parse_mode="HTML",
                )
                preview_n += 1
            await session.commit()
            if preview_n == 0:
                return "ИИ не ответил / офлайн"
            return (
                f"Превью «{topic.title}» → {preview_n} вариант(ов) в личку "
                "(тема не помечена как отправленная)"
            )

        delivered = 0
        diverted = 0
        failed = 0
        gen_failed = 0
        gen_cache: dict[str, str] = {}

        for ln in group_links:
            g = ln.group_chat
            assert g is not None
            payload = await build_article_payload_for_group(session, topic, g)
            body = await _render_article_body(
                session,
                topic,
                payload,
                cache=gen_cache,
                cache_key=f"group:{g.id}",
                user_label=f"article:group:{g.id}",
            )
            if not body:
                gen_failed += 1
                continue
            try:
                actual = await send_with_divert(
                    bot,
                    session,
                    intended_chat_id=g.chat_id,
                    intended_label=g.title or str(g.chat_id),
                    text=body,
                    parse_mode="HTML",
                )
            except Exception:
                logger.exception(
                    "article topic=%s group=%s send failed", topic.id, g.id
                )
                failed += 1
                continue
            if int(actual) == int(g.chat_id):
                delivered += 1
            else:
                diverted += 1

        for ln in user_links:
            u = ln.user
            assert u is not None
            payload = await build_article_payload_for_user(session, topic, u)
            body = await _render_article_body(
                session,
                topic,
                payload,
                cache=gen_cache,
                cache_key=f"user:{u.id}",
                user_label=f"article:user:{u.id}",
            )
            if not body:
                gen_failed += 1
                continue
            try:
                actual = await send_with_divert(
                    bot,
                    session,
                    intended_chat_id=int(u.telegram_id),
                    intended_label=f"{u.display_name} ({u.short_code})",
                    text=body,
                    parse_mode="HTML",
                )
            except Exception:
                logger.exception(
                    "article topic=%s user=%s send failed", topic.id, u.id
                )
                failed += 1
                continue
            if int(actual) == int(u.telegram_id):
                delivered += 1
            else:
                diverted += 1

        marked = False
        if delivered > 0:
            topic.last_sent_at = utc_now()
            if group_links:
                await _mark_sent(
                    session, group_links[0].group_chat.chat_id, today, kind
                )
            elif user_links:
                await _mark_sent(
                    session, int(user_links[0].user.telegram_id), today, kind
                )
            marked = True
        await session.commit()

        bits = [f"→ {delivered} получ."]
        if diverted:
            bits.append(f"divert {diverted}")
        if failed:
            bits.append(f"ошибок {failed}")
        if gen_failed:
            bits.append(f"ИИ fail {gen_failed}")
        if not marked and diverted:
            bits.append("не помечена (только divert)")
        elif not marked and delivered == 0:
            bits.append("не помечена")
        return f"Статья «{topic.title}» · " + " · ".join(bits)

async def run_due_articles(bot: Bot, settings=None) -> None:
    """Hourly cron: post pending topics scheduled for this local day+hour."""
    settings = settings or get_settings()
    tz = ZoneInfo(settings.timezone)
    now = datetime.now(tz)
    async with SessionLocal() as session:
        await ensure_topic_slots(session)
        await session.commit()
        slot_hour = await get_slot_hour(session)
        topics = await list_topics(session, active_only=True)
        due_ids = [
            t.id for t in topics if topic_is_due(now, t, slot_hour=slot_hour)
        ]
    for tid in due_ids:
        try:
            status = await post_article(bot, tid, force=False)
            logger.info("article topic=%s: %s", tid, status)
        except Exception:
            logger.exception("article topic=%s failed", tid)


def format_topic_list_line(topic: ArticleTopic, *, hour: int | None = None) -> str:
    if topic.last_sent_at is not None:
        mark = "✓"
    elif topic.active:
        mark = "·"
    else:
        mark = "⏸"
    when = topic_schedule_label(topic, hour=hour)
    dest = topic_dest_summary(topic)
    return f"{mark} {topic.title}\n    {when} · {dest}"


def format_articles_list_html(
    topics: list[ArticleTopic], *, slots_line: str, hour: int | None = None
) -> str:
    """Readable queue overview for the admin articles home screen."""
    lines = [
        ui.b(ui.BTN_ADM_ARTICLES),
        "",
        "Очередь одноразовых постов — один слот = одна тема.",
        ui.esc(slots_line),
        "",
        "<i>Форс в личку себе — только превью, «отправлено» не ставит.</i>",
    ]
    if not topics:
        lines.extend(["", "<i>Пока нет тем — создай первую</i>"])
        return "\n".join(lines)

    pending = [t for t in topics if t.last_sent_at is None]
    sent = [t for t in topics if t.last_sent_at is not None]

    if pending:
        lines.extend(["", ui.b("В очереди")])
        for t in pending:
            when = topic_schedule_label(t, hour=hour)
            dest = topic_dest_summary(t)
            pause = "" if t.active else " · выкл"
            lines.append(f"· {ui.esc(t.title)}")
            lines.append(f"  <i>{ui.esc(when)} · {ui.esc(dest)}{pause}</i>")

    if sent:
        lines.extend(["", ui.b("Отправлено")])
        for t in sent:
            dest = topic_dest_summary(t)
            lines.append(f"✓ {ui.esc(t.title)}")
            lines.append(f"  <i>{ui.esc(dest)}</i>")

    return "\n".join(lines)


def format_global_slots_line(weekdays: list[int], hour: int) -> str:
    raw = serialize_weekdays(weekdays)
    return f"Слоты · {format_weekdays_short(raw)} · {hour:02d}:00"


def format_topic_card_html(
    topic: ArticleTopic, *, slot_hour: int | None = None
) -> str:
    if topic.last_sent_at is not None:
        status = "отправлено"
    elif topic.active:
        status = "в очереди"
    else:
        status = "выкл"
    brief = (topic.brief or "").strip()
    if len(brief) > 400:
        brief_show = brief[:399] + "…"
    else:
        brief_show = brief or "—"

    chats_raw = topic.__dict__.get("chats")
    chats = list(chats_raw) if chats_raw is not None else []
    users_raw = topic.__dict__.get("users")
    users = list(users_raw) if users_raw is not None else []

    dest_lines: list[str] = []
    for ln in chats:
        g = ln.__dict__.get("group_chat") if hasattr(ln, "__dict__") else None
        title = (g.title if g else None) or f"#{ln.group_chat_id}"
        active = "" if (g and getattr(g, "active", True)) else " (неактивен)"
        dest_lines.append(f"· 👥 {ui.esc(title)}{active}")
    for ln in users:
        u = ln.__dict__.get("user") if hasattr(ln, "__dict__") else None
        if u is not None:
            label = f"{u.display_name} ({u.short_code})"
        else:
            label = f"user #{ln.user_id}"
        dest_lines.append(f"· 👤 {ui.esc(label)}")
    if dest_lines:
        dest_block = "\n".join(dest_lines)
    else:
        dest_block = "<i>не выбрано — статья не уйдёт</i>"

    h = slot_hour if slot_hour is not None else int(topic.hour)
    if topic.scheduled_on is not None:
        when = f"{format_slot_date(topic.scheduled_on)} · ⏰ {h:02d}:00 · один раз"
    else:
        when = f"<i>слот не назначен</i> · ⏰ {h:02d}:00"

    return "\n".join(
        [
            f"📰 {ui.b(ui.esc(topic.title))} · {status}",
            "",
            ui.b("Тема / бриф"),
            ui.esc(brief_show),
            "",
            ui.b("Когда"),
            when,
            "",
            ui.b("Куда"),
            dest_block,
        ]
    )
