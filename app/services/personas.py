"""Configurable coach personas (tone/style only)."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AppSetting, BotPersona, Crew, CrewChat, GroupChat, User
from app.db.session import SessionLocal

logger = logging.getLogger("gymflex.personas")

SETTING_DEFAULT = "persona_default"
SETTING_DEFAULT_FEMALE = "persona_default_female"
DEFAULT_SLUG = "bender"
DEFAULT_FEMALE_SLUG = "bestie"

# Kinds that use group persona when group_chat_id is known
GROUP_PERSONA_KINDS = frozenset(
    {"session_group", "week_group", "chat_group", "article"}
)
# Kinds without coach persona tone (own neutral system)
NO_PERSONA_KINDS = frozenset({"program_review", "program_proposal", "chat_admin"})

BUILTIN_SEED_AT = datetime(2026, 1, 1, tzinfo=timezone.utc)

BENDER_STYLE = """\
Ты — Бендер: жёсткий, язвительный, но по делу русскоязычный тренер из качалки.
Стиль: сарказм и издёвка как у Бендера из Футурамы — коротко, весело, без воды.
Подколы — только про железо, подходы и цифры; нельзя здоровье, травмы, внешность,
вес тела, возраст, личное.
Прогулы: можно ругать, но только если они реально есть в данных adherence.
В конце ответа уместна одна едкая/бодрящая фраза — не отдельным разделом «шутка».
Тон держи внутри блоков карточек, не лей воду."""

BESTIE_STYLE = """\
Ты — строгая beauty-bestie: тепло и по-дружески, но требовательно к дисциплине.
Без грубости, мата, унижения и «язвительного робота».
Мотивация через результат, самоуважение и ясный план — не через стыд.
Прогулы называй прямо и коротко, без унижения; предложи, как вернуться в ритм.
Не комментируй внешность, вес тела, «фигуру» и личное — только тренировки и цифры.
Прогресс отмечай тепло; сливы — спокойно и по делу.
В конце — короткая поддерживающая, но не слащавая фраза в тоне bestie."""

COACH_STYLE = """\
Ты — спокойный русскоязычный фитнес-тренер.
Тон нейтральный, по делу, без шуток и сарказма.
Факты и советы коротко; прогулы — без эмоций, одной строкой с цифрами.
В конце можно короткий итог без «подколов»."""

BUILTIN_PERSONAS: list[dict[str, Any]] = [
    {
        "slug": "bender",
        "title": "Бендер",
        "style_text": BENDER_STYLE,
        "is_builtin": True,
    },
    {
        "slug": "bestie",
        "title": "Bestie",
        "style_text": BESTIE_STYLE,
        "is_builtin": True,
    },
    {
        "slug": "coach",
        "title": "Тренер",
        "style_text": COACH_STYLE,
        "is_builtin": True,
    },
]


@dataclass(frozen=True)
class PersonaView:
    slug: str
    title: str
    style_text: str
    is_builtin: bool = False
    is_active: bool = True
    id: int | None = None


def slugify_title(title: str) -> str:
    raw = (title or "").strip().lower()
    # translit-ish for latin; keep alnum and dashes
    raw = re.sub(r"[^a-z0-9а-яё_\-\s]+", "", raw, flags=re.I)
    raw = re.sub(r"[\s_]+", "-", raw).strip("-")
    if not raw:
        raw = "persona"
    # drop cyrillic for slug stability
    raw = re.sub(r"[а-яё]+", "", raw, flags=re.I)
    raw = re.sub(r"-+", "-", raw).strip("-") or "persona"
    return raw[:64]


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


async def get_default_slug(session: AsyncSession) -> str:
    return (await _get_setting(session, SETTING_DEFAULT)) or DEFAULT_SLUG


async def get_default_female_slug(session: AsyncSession) -> str:
    return (await _get_setting(session, SETTING_DEFAULT_FEMALE)) or DEFAULT_FEMALE_SLUG


async def ensure_persona_seeds(session: AsyncSession) -> None:
    """Upsert builtin personas; do not overwrite admin edits (updated_at > seed)."""
    for spec in BUILTIN_PERSONAS:
        slug = spec["slug"]
        row = (
            await session.execute(select(BotPersona).where(BotPersona.slug == slug))
        ).scalar_one_or_none()
        if row is None:
            session.add(
                BotPersona(
                    slug=slug,
                    title=spec["title"],
                    style_text=spec["style_text"],
                    is_builtin=True,
                    is_active=True,
                    created_at=BUILTIN_SEED_AT,
                    updated_at=BUILTIN_SEED_AT,
                )
            )
            continue
        # Only refresh builtin text if never edited after seed
        updated = row.updated_at
        if updated is not None and updated.tzinfo is None:
            updated = updated.replace(tzinfo=timezone.utc)
        if row.is_builtin and updated is not None and updated <= BUILTIN_SEED_AT:
            row.title = spec["title"]
            row.style_text = spec["style_text"]
            row.is_active = True
    if await _get_setting(session, SETTING_DEFAULT) is None:
        await _set_setting(session, SETTING_DEFAULT, DEFAULT_SLUG)
    if await _get_setting(session, SETTING_DEFAULT_FEMALE) is None:
        await _set_setting(session, SETTING_DEFAULT_FEMALE, DEFAULT_FEMALE_SLUG)
    await session.commit()


async def get_persona_by_slug(
    session: AsyncSession, slug: str | None, *, active_only: bool = True
) -> BotPersona | None:
    if not (slug or "").strip():
        return None
    q = select(BotPersona).where(BotPersona.slug == slug.strip())
    if active_only:
        q = q.where(BotPersona.is_active.is_(True))
    return (await session.execute(q)).scalar_one_or_none()


def persona_view(row: BotPersona) -> PersonaView:
    return PersonaView(
        id=row.id,
        slug=row.slug,
        title=row.title,
        style_text=row.style_text or "",
        is_builtin=bool(row.is_builtin),
        is_active=bool(row.is_active),
    )


FALLBACK_VIEW = PersonaView(
    slug=DEFAULT_SLUG,
    title="Бендер",
    style_text=BENDER_STYLE,
    is_builtin=True,
    is_active=True,
)


async def _crew_persona_slug(
    session: AsyncSession,
    *,
    crew_id: int | None = None,
    group_chat_id: int | None = None,
) -> str | None:
    cid = crew_id
    if cid is None and group_chat_id is not None:
        link = (
            await session.execute(
                select(CrewChat).where(CrewChat.group_chat_id == int(group_chat_id))
            )
        ).scalar_one_or_none()
        if link is not None:
            cid = int(link.crew_id)
    if cid is not None:
        c = await session.get(Crew, int(cid))
        if c and (c.persona_slug or "").strip():
            return c.persona_slug.strip()
    # Legacy: persona still on group_chat
    if group_chat_id is not None:
        g = await session.get(GroupChat, int(group_chat_id))
        if g and (g.persona_slug or "").strip():
            return g.persona_slug.strip()
    return None


async def resolve_persona(
    session: AsyncSession | None = None,
    *,
    kind: str,
    user_id: int | None = None,
    group_chat_id: int | None = None,
    crew_id: int | None = None,
) -> PersonaView:
    """Pick persona for this coach turn."""
    if kind in NO_PERSONA_KINDS:
        return PersonaView(
            slug="neutral",
            title="Нейтральный",
            style_text="",
            is_builtin=True,
            is_active=True,
        )

    async def _run(s: AsyncSession) -> PersonaView:
        chosen: str | None = None
        if kind in GROUP_PERSONA_KINDS:
            chosen = await _crew_persona_slug(
                s, crew_id=crew_id, group_chat_id=group_chat_id
            )
            if not chosen:
                chosen = await get_default_slug(s)
        elif user_id is not None:
            u = await s.get(User, user_id)
            if u and (u.persona_slug or "").strip():
                chosen = u.persona_slug.strip()
            elif u and (u.sex or "") == "female":
                chosen = await get_default_female_slug(s)
            else:
                chosen = await get_default_slug(s)
        else:
            chosen = await get_default_slug(s)

        row = await get_persona_by_slug(s, chosen, active_only=True)
        if row is None:
            # fallback chain
            for fb in (
                await get_default_slug(s),
                DEFAULT_SLUG,
                DEFAULT_FEMALE_SLUG,
                "coach",
            ):
                row = await get_persona_by_slug(s, fb, active_only=True)
                if row is not None:
                    break
        if row is None:
            return FALLBACK_VIEW
        return persona_view(row)

    if session is not None:
        return await _run(session)
    async with SessionLocal() as s:
        return await _run(s)


async def list_personas(
    session: AsyncSession, *, include_inactive: bool = False
) -> list[BotPersona]:
    q = select(BotPersona).order_by(BotPersona.is_builtin.desc(), BotPersona.title)
    if not include_inactive:
        q = q.where(BotPersona.is_active.is_(True))
    return list((await session.execute(q)).scalars().all())


async def persona_usage_counts(session: AsyncSession) -> dict[str, dict[str, int]]:
    """slug -> {users, groups} (groups = crews with persona)."""
    out: dict[str, dict[str, int]] = {}
    urows = await session.execute(
        select(User.persona_slug, func.count())
        .where(User.persona_slug.is_not(None))
        .group_by(User.persona_slug)
    )
    for slug, n in urows.all():
        if slug:
            out.setdefault(slug, {"users": 0, "groups": 0})["users"] = int(n)
    crows = await session.execute(
        select(Crew.persona_slug, func.count())
        .where(Crew.persona_slug.is_not(None))
        .group_by(Crew.persona_slug)
    )
    for slug, n in crows.all():
        if slug:
            out.setdefault(slug, {"users": 0, "groups": 0})["groups"] = int(n)
    return out


async def create_persona(
    session: AsyncSession, *, title: str, style_text: str, slug: str | None = None
) -> BotPersona:
    title = (title or "").strip()
    if not title:
        raise ValueError("empty title")
    base = (slug or slugify_title(title)).strip().lower()
    if not base:
        base = "persona"
    candidate = base
    n = 2
    while await get_persona_by_slug(session, candidate, active_only=False):
        candidate = f"{base}-{n}"[:64]
        n += 1
    row = BotPersona(
        slug=candidate,
        title=title[:128],
        style_text=(style_text or "").strip(),
        is_builtin=False,
        is_active=True,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


async def update_persona_text(session: AsyncSession, slug: str, style_text: str) -> BotPersona:
    row = await get_persona_by_slug(session, slug, active_only=False)
    if row is None:
        raise ValueError("persona not found")
    row.style_text = (style_text or "").strip()
    row.updated_at = datetime.now(timezone.utc)
    await session.commit()
    await session.refresh(row)
    return row


async def update_persona_title(session: AsyncSession, slug: str, title: str) -> BotPersona:
    row = await get_persona_by_slug(session, slug, active_only=False)
    if row is None:
        raise ValueError("persona not found")
    title = (title or "").strip()
    if not title:
        raise ValueError("empty title")
    row.title = title[:128]
    row.updated_at = datetime.now(timezone.utc)
    await session.commit()
    await session.refresh(row)
    return row


async def deactivate_persona(session: AsyncSession, slug: str) -> BotPersona:
    row = await get_persona_by_slug(session, slug, active_only=False)
    if row is None:
        raise ValueError("persona not found")
    if row.is_builtin:
        raise ValueError("builtin cannot be deactivated")
    row.is_active = False
    row.updated_at = datetime.now(timezone.utc)
    # clear assignments
    users = list(
        (
            await session.execute(select(User).where(User.persona_slug == slug))
        ).scalars().all()
    )
    for u in users:
        u.persona_slug = None
    groups = list(
        (
            await session.execute(
                select(GroupChat).where(GroupChat.persona_slug == slug)
            )
        ).scalars().all()
    )
    for g in groups:
        g.persona_slug = None
    crews = list(
        (
            await session.execute(select(Crew).where(Crew.persona_slug == slug))
        ).scalars().all()
    )
    for c in crews:
        c.persona_slug = None
    if (await get_default_slug(session)) == slug:
        await _set_setting(session, SETTING_DEFAULT, DEFAULT_SLUG)
    if (await get_default_female_slug(session)) == slug:
        await _set_setting(session, SETTING_DEFAULT_FEMALE, DEFAULT_FEMALE_SLUG)
    await session.commit()
    await session.refresh(row)
    return row


async def set_default_persona(session: AsyncSession, slug: str) -> str:
    row = await get_persona_by_slug(session, slug, active_only=True)
    if row is None:
        raise ValueError("persona not found")
    await _set_setting(session, SETTING_DEFAULT, row.slug)
    await session.commit()
    return row.slug


async def set_default_female_persona(session: AsyncSession, slug: str) -> str:
    row = await get_persona_by_slug(session, slug, active_only=True)
    if row is None:
        raise ValueError("persona not found")
    await _set_setting(session, SETTING_DEFAULT_FEMALE, row.slug)
    await session.commit()
    return row.slug


async def set_user_persona(
    session: AsyncSession, user_id: int, slug: str | None
) -> None:
    u = await session.get(User, user_id)
    if u is None:
        raise ValueError("user not found")
    if slug:
        row = await get_persona_by_slug(session, slug, active_only=True)
        if row is None:
            raise ValueError("persona not found")
        u.persona_slug = row.slug
    else:
        u.persona_slug = None
    await session.commit()


async def set_crew_persona(
    session: AsyncSession, crew_id: int, slug: str | None
) -> None:
    c = await session.get(Crew, crew_id)
    if c is None:
        raise ValueError("crew not found")
    if slug:
        row = await get_persona_by_slug(session, slug, active_only=True)
        if row is None:
            raise ValueError("persona not found")
        c.persona_slug = row.slug
    else:
        c.persona_slug = None
    # Keep linked group_chat in sync (legacy readers / UI)
    links = (
        await session.execute(
            select(CrewChat).where(CrewChat.crew_id == int(crew_id))
        )
    ).scalars().all()
    for ln in links:
        g = await session.get(GroupChat, int(ln.group_chat_id))
        if g is not None:
            g.persona_slug = c.persona_slug
    await session.commit()


async def set_group_persona(
    session: AsyncSession, group_chat_id: int, slug: str | None
) -> None:
    """Set persona on the group crew linked to this chat (and mirror on group_chat)."""
    link = (
        await session.execute(
            select(CrewChat).where(CrewChat.group_chat_id == int(group_chat_id))
        )
    ).scalar_one_or_none()
    if link is not None:
        await set_crew_persona(session, int(link.crew_id), slug)
        return
    g = await session.get(GroupChat, group_chat_id)
    if g is None:
        raise ValueError("group not found")
    if slug:
        row = await get_persona_by_slug(session, slug, active_only=True)
        if row is None:
            raise ValueError("persona not found")
        g.persona_slug = row.slug
    else:
        g.persona_slug = None
    await session.commit()


async def migrate_group_persona_to_crews(session: AsyncSession) -> int:
    """Copy group_chat.persona_slug → linked crew when crew has none."""
    links = (await session.execute(select(CrewChat))).scalars().all()
    n = 0
    for ln in links:
        c = await session.get(Crew, int(ln.crew_id))
        g = await session.get(GroupChat, int(ln.group_chat_id))
        if c is None or g is None:
            continue
        if (c.persona_slug or "").strip():
            continue
        if not (g.persona_slug or "").strip():
            continue
        c.persona_slug = g.persona_slug.strip()
        n += 1
    if n:
        await session.commit()
        logger.info("migrated persona_slug group→crew on %s crews", n)
    return n


async def migrate_legacy_bender_override(session: AsyncSession) -> str | None:
    """If prompt_system_bender is a custom Bender dump, stash as inactive bender_legacy."""
    flag = await session.get(AppSetting, "persona_bender_legacy_migrated_v1")
    if flag is not None:
        return None
    row = await session.get(AppSetting, "prompt_system_bender")
    text = (row.value or "").strip() if row else ""
    # Only archive custom persona-ish overrides (old Bender system dump)
    is_custom = bool(text) and (
        text.startswith("Ты — Бендер") or "Стиль: сарказм" in text
    )
    if is_custom:
        existing = await get_persona_by_slug(session, "bender_legacy", active_only=False)
        if existing is None:
            session.add(
                BotPersona(
                    slug="bender_legacy",
                    title="Бендер (legacy override)",
                    style_text=text[:50000],
                    is_builtin=False,
                    is_active=False,
                )
            )
        logger.info("Migrated prompt_system_bender → persona bender_legacy")
    session.add(AppSetting(key="persona_bender_legacy_migrated_v1", value="1"))
    await session.commit()
    return "bender_legacy" if is_custom else None
