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


async def fix_active_crew(session: AsyncSession, user: User) -> int | None:
    """Point active_crew_id at a crew the user belongs to.

    Group wins over solo. A solo membership may stay, but the program
    follows the group. Otherwise a user added to a group chat keeps the
    empty solo program (active_crew_id never leaves the solo row).
    An already active group crew is left as-is.
    """
    crews = await list_user_crews(session, user.id)
    ids = {c.id for c in crews}
    groups = [c for c in crews if c.kind == CrewKind.group]
    if user.active_crew_id and user.active_crew_id in ids:
        current = next(c for c in crews if c.id == user.active_crew_id)
        if current.kind == CrewKind.group or not groups:
            return user.active_crew_id
    pick = groups[0] if groups else (crews[0] if crews else None)
    if pick is None:
        pick = await ensure_solo_crew(session, user)
    user.active_crew_id = pick.id
    return pick.id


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
        for uid in want - current:
            await add_member(session, crew_id, uid)
            added += 1
        for uid in current - want:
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
