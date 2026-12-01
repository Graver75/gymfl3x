"""Crew (тусовка) membership: 1 GroupChat = 1 Crew + solo crews."""

from __future__ import annotations

import logging
from typing import Any

from aiogram import Bot
from aiogram.enums import ChatMemberStatus
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import (
    Crew,
    CrewChat,
    CrewKind,
    CrewMember,
    GroupChat,
    User,
    WorkoutTemplate,
)

logger = logging.getLogger("gymflex.crew")

MEMBER_OK = {
    ChatMemberStatus.CREATOR,
    ChatMemberStatus.ADMINISTRATOR,
    ChatMemberStatus.MEMBER,
    ChatMemberStatus.RESTRICTED,
}


def active_crew_id(user: User) -> int | None:
    return getattr(user, "active_crew_id", None)


async def get_crew(session: AsyncSession, crew_id: int) -> Crew | None:
    return await session.get(Crew, crew_id)


async def list_crews(session: AsyncSession) -> list[Crew]:
    return list(
        (
            await session.execute(
                select(Crew).order_by(Crew.kind.asc(), Crew.id.asc())
            )
        )
        .scalars()
        .all()
    )


async def list_user_crews(session: AsyncSession, user_id: int) -> list[Crew]:
    rows = (
        await session.execute(
            select(Crew)
            .join(CrewMember, CrewMember.crew_id == Crew.id)
            .where(CrewMember.user_id == user_id)
            .order_by(Crew.kind.asc(), Crew.id.asc())
        )
    ).scalars().all()
    return list(rows)


async def crew_member_user_ids(session: AsyncSession, crew_id: int) -> set[int]:
    ids = (
        await session.execute(
            select(CrewMember.user_id).where(CrewMember.crew_id == crew_id)
        )
    ).scalars().all()
    return {int(i) for i in ids}


async def _manual_member_ids(session: AsyncSession, crew_id: int) -> set[int]:
    ids = (
        await session.execute(
            select(CrewMember.user_id).where(
                CrewMember.crew_id == crew_id, CrewMember.manual.is_(True)
            )
        )
    ).scalars().all()
    return {int(i) for i in ids}


async def add_member(session: AsyncSession, crew_id: int, user_id: int) -> bool:
    existing = (
        await session.execute(
            select(CrewMember).where(
                CrewMember.crew_id == crew_id, CrewMember.user_id == user_id
            )
        )
    ).scalar_one_or_none()
    if existing:
        return False
    session.add(CrewMember(crew_id=crew_id, user_id=user_id))
    return True


async def remove_member(session: AsyncSession, crew_id: int, user_id: int) -> bool:
    row = (
        await session.execute(
            select(CrewMember).where(
                CrewMember.crew_id == crew_id, CrewMember.user_id == user_id
            )
        )
    ).scalar_one_or_none()
    if not row:
        return False
    await session.delete(row)
    return True


async def ensure_crew_for_group(
    session: AsyncSession, group: GroupChat
) -> Crew:
    """1 GroupChat = 1 Crew (mode A)."""
    link = (
        await session.execute(
            select(CrewChat).where(CrewChat.group_chat_id == group.id)
        )
    ).scalar_one_or_none()
    if link:
        crew = await session.get(Crew, link.crew_id)
        if crew:
            title = (group.title or "").strip()
            if title and crew.name != title:
                crew.name = title[:128]
            return crew
    name = (group.title or f"Чат {group.chat_id}")[:128]
    crew = Crew(name=name, kind=CrewKind.group)
    session.add(crew)
    await session.flush()
    session.add(CrewChat(crew_id=crew.id, group_chat_id=group.id))
    await session.flush()
    return crew


async def ensure_solo_crew(session: AsyncSession, user: User) -> Crew:
    """Solo crew for users not in any group crew; grant program_admin."""
    # Prefer existing solo membership
    solos = (
        await session.execute(
            select(Crew)
            .join(CrewMember, CrewMember.crew_id == Crew.id)
            .where(
                CrewMember.user_id == user.id,
                Crew.kind == CrewKind.solo,
            )
        )
    ).scalars().all()
    if solos:
        crew = solos[0]
    else:
        name = f"Solo · {user.short_code or user.display_name}"[:128]
        crew = Crew(name=name, kind=CrewKind.solo)
        session.add(crew)
        await session.flush()
        session.add(CrewMember(crew_id=crew.id, user_id=user.id))
        await session.flush()
    if not user.is_program_admin and not user.is_admin:
        user.is_program_admin = True
    if not user.active_crew_id:
        user.active_crew_id = crew.id
    return crew


async def create_solo_program(
    session: AsyncSession, user: User, name: str
) -> Crew:
    """Create an additional solo crew and make it active. Caller commits."""
    label = (name or f"Solo · {user.short_code or user.display_name}").strip()[:128]
    crew = Crew(name=label or "Моя программа", kind=CrewKind.solo)
    session.add(crew)
    await session.flush()
    session.add(CrewMember(crew_id=crew.id, user_id=user.id, manual=True))
    await session.flush()
    if not user.is_program_admin and not user.is_admin:
        user.is_program_admin = True
    user.active_crew_id = crew.id
    return crew


async def crew_ids_with_templates(session: AsyncSession, crew_ids: list[int]) -> set[int]:
    if not crew_ids:
        return set()
    rows = (
        await session.execute(
            select(WorkoutTemplate.crew_id)
            .where(WorkoutTemplate.crew_id.in_(crew_ids))
            .distinct()
        )
    ).scalars().all()
    return {int(r) for r in rows if r is not None}


async def fix_active_crew(session: AsyncSession, user: User) -> int | None:
    """Point active_crew_id at a crew the user belongs to.

    A chosen program the user still belongs to is kept. The only override:
    an empty solo (no day templates) yields to a group program, otherwise a
    user added to a chat would sit on the blank solo forever.
    """
    crews = await list_user_crews(session, user.id)
    groups = [c for c in crews if c.kind == CrewKind.group]
    filled = await crew_ids_with_templates(session, [c.id for c in crews])
    current = next((c for c in crews if c.id == user.active_crew_id), None)
    if current is not None and (
        current.kind == CrewKind.group or current.id in filled or not groups
    ):
        return current.id
    pick = (
        next((g for g in groups if g.id in filled), None)
        or (groups[0] if groups else None)
        or (crews[0] if crews else None)
    )
    if pick is None:
        pick = await ensure_solo_crew(session, user)
    user.active_crew_id = pick.id
    return pick.id


async def set_active_program(session: AsyncSession, user: User, crew_id: int) -> bool:
    """Make crew_id the user's program. Only crews the user belongs to. No commit."""
    if not await is_member(session, crew_id, user.id):
        return False
    user.active_crew_id = crew_id
    return True


async def set_program_access(
    session: AsyncSession,
    user: User,
    crew_id: int,
    enabled: bool,
    *,
    make_active: bool = True,
) -> bool:
    """Admin grant/revoke of one program; other memberships untouched. No commit.

    Granted rows are ``manual`` so chat sync keeps them. On grant, the program
    becomes active unless ``make_active`` is False. Returns True on a membership
    change (activation-only is still performed when requested).
    """
    row = (
        await session.execute(
            select(CrewMember).where(
                CrewMember.crew_id == crew_id, CrewMember.user_id == user.id
            )
        )
    ).scalar_one_or_none()
    if enabled:
        changed = False
        if row is not None:
            if not row.manual:
                row.manual = True
                changed = True
        else:
            session.add(CrewMember(crew_id=crew_id, user_id=user.id, manual=True))
            await session.flush()
            changed = True
        if make_active:
            await set_active_program(session, user, crew_id)
        return changed
    if row is None:
        return False
    await session.delete(row)
    await session.flush()
    if user.active_crew_id == crew_id:
        user.active_crew_id = None
    await fix_active_crew(session, user)
    return True


async def move_member(
    session: AsyncSession,
    user: User,
    source_crew_id: int,
    dest_crew_id: int | None,
) -> Crew:
    """Leave source and join dest. None dest means the user's own solo.

    Sets active_crew_id to the destination so «Программа» follows.
    Landing on solo drops group memberships; otherwise the next
    fix_active_crew would snap the program back to the group.
    A later «Пересчитать тусовки» still restores Telegram group membership
    and the group program wins again.
    """
    if not await is_member(session, source_crew_id, user.id):
        raise ValueError("not a member")
    if dest_crew_id is None:
        dest = await ensure_solo_crew(session, user)
    else:
        dest = await get_crew(session, dest_crew_id)
        if dest is None or dest.kind != CrewKind.group:
            raise LookupError("dest")
        await add_member(session, dest.id, user.id)
    if dest.id != source_crew_id:
        await remove_member(session, source_crew_id, user.id)
    if dest.kind == CrewKind.solo:
        for crew in await list_user_crews(session, user.id):
            if crew.kind == CrewKind.group:
                await remove_member(session, crew.id, user.id)
    user.active_crew_id = dest.id
    return dest


async def crew_for_group_chat(
    session: AsyncSession, group: GroupChat
) -> Crew | None:
    link = (
        await session.execute(
            select(CrewChat).where(CrewChat.group_chat_id == group.id)
        )
    ).scalar_one_or_none()
    if not link:
        return None
    return await session.get(Crew, link.crew_id)


async def is_member(session: AsyncSession, crew_id: int, user_id: int) -> bool:
    row = (
        await session.execute(
            select(CrewMember.id).where(
                CrewMember.crew_id == crew_id, CrewMember.user_id == user_id
            )
        )
    ).scalar_one_or_none()
    return row is not None


async def _probe_member(bot: Bot, chat_id: int, telegram_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id, telegram_id)
        return member.status in MEMBER_OK
    except Exception as exc:
        logger.debug("get_chat_member %s/%s: %s", chat_id, telegram_id, exc)
        return False


async def sync_crews(session: AsyncSession, bot: Bot) -> dict[str, Any]:
    """
    Mode A: ensure crew per active GroupChat; probe users; solo for orphans.
    Returns stats for admin UI.
    """
    groups = list(
        (
            await session.execute(select(GroupChat).where(GroupChat.active.is_(True)))
        )
        .scalars()
        .all()
    )
    users = list((await session.execute(select(User))).scalars().all())

    created_crews = 0
    for g in groups:
        before = (
            await session.execute(
                select(CrewChat).where(CrewChat.group_chat_id == g.id)
            )
        ).scalar_one_or_none()
        await ensure_crew_for_group(session, g)
        if before is None:
            created_crews += 1

    await session.flush()

    # Map group.id -> crew_id
    links = list((await session.execute(select(CrewChat))).scalars().all())
    group_to_crew = {link.group_chat_id: link.crew_id for link in links}

    added = 0
    removed = 0
    # Desired memberships from probes: crew_id -> set(user_id)
    desired: dict[int, set[int]] = {cid: set() for cid in group_to_crew.values()}

    for g in groups:
        crew_id = group_to_crew.get(g.id)
        if not crew_id:
            continue
        for u in users:
            if await _probe_member(bot, g.chat_id, u.telegram_id):
                desired[crew_id].add(u.id)

    for crew_id, want in desired.items():
        current = await crew_member_user_ids(session, crew_id)
        manual = await _manual_member_ids(session, crew_id)
        for uid in want - current:
            await add_member(session, crew_id, uid)
            added += 1
        for uid in current - want - manual:
            # Don't strip solo-only users from group crews incorrectly —
            # only remove if this crew is a group crew
            crew = await session.get(Crew, crew_id)
            if crew and crew.kind == CrewKind.group:
                await remove_member(session, crew_id, uid)
                removed += 1

    # Orphans (no group-crew membership) → solo
    solo_created = 0
    for u in users:
        group_memberships = (
            await session.execute(
                select(CrewMember)
                .join(Crew, Crew.id == CrewMember.crew_id)
                .where(
                    CrewMember.user_id == u.id,
                    Crew.kind == CrewKind.group,
                )
            )
        ).scalars().all()
        if not group_memberships:
            before = (
                await session.execute(
                    select(Crew)
                    .join(CrewMember, CrewMember.crew_id == Crew.id)
                    .where(
                        CrewMember.user_id == u.id,
                        Crew.kind == CrewKind.solo,
                    )
                )
            ).scalar_one_or_none()
            await ensure_solo_crew(session, u)
            if before is None:
                solo_created += 1
        await fix_active_crew(session, u)

    await session.commit()
    return {
        "groups": len(groups),
        "users": len(users),
        "crews_created": created_crews,
        "members_added": added,
        "members_removed": removed,
        "solos_created": solo_created,
    }


async def sync_user_crews(
    session: AsyncSession, bot: Bot, user: User
) -> tuple[list[Crew], bool]:
    """Probe one user's membership in active group chats. No commit.

    Adds missing chat programs, drops auto memberships of chats the user left
    (admin-granted ``manual`` rows stay). Returns (new crews, active changed).
    """
    groups = list(
        (
            await session.execute(select(GroupChat).where(GroupChat.active.is_(True)))
        ).scalars().all()
    )
    before_active = user.active_crew_id
    added: list[Crew] = []
    for g in groups:
        crew = await ensure_crew_for_group(session, g)
        try:
            member = await bot.get_chat_member(g.chat_id, user.telegram_id)
        except Exception as exc:
            logger.debug("sync_user_crews probe %s/%s: %s", g.chat_id, user.telegram_id, exc)
            continue
        inside = member.status in MEMBER_OK
        row = (
            await session.execute(
                select(CrewMember).where(
                    CrewMember.crew_id == crew.id, CrewMember.user_id == user.id
                )
            )
        ).scalar_one_or_none()
        if inside and row is None:
            session.add(CrewMember(crew_id=crew.id, user_id=user.id))
            added.append(crew)
        elif not inside and row is not None and not row.manual:
            await session.delete(row)
    await session.flush()
    await fix_active_crew(session, user)
    return added, user.active_crew_id != before_active


async def crew_summary(session: AsyncSession, crew: Crew) -> dict[str, Any]:
    members = (
        await session.execute(
            select(User)
            .join(CrewMember, CrewMember.user_id == User.id)
            .where(CrewMember.crew_id == crew.id)
            .order_by(User.short_code)
        )
    ).scalars().all()
    chats = (
        await session.execute(
            select(GroupChat)
            .join(CrewChat, CrewChat.group_chat_id == GroupChat.id)
            .where(CrewChat.crew_id == crew.id)
        )
    ).scalars().all()
    return {
        "crew": crew,
        "members": list(members),
        "chats": list(chats),
    }
