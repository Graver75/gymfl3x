"""Long-term coach memory (web-chat style notes), separate from dialog history."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import NnCoachMemory

MAX_MEMORIES = 30
MAX_MEMORY_LEN = 400

_REMEMBER = re.compile(
    r"^(?:запомни|не\s+забудь|зафиксируй)(?:\s*[,:]?\s*|\s+что\s+)(.+)$",
    re.IGNORECASE | re.DOTALL,
)
_FORGET_ALL = re.compile(
    r"^(?:забудь\s+вс[её]|очисти\s+память|удали\s+(?:всю\s+)?память)\s*[.!]?$",
    re.IGNORECASE,
)
_FORGET_ONE = re.compile(
    r"^(?:забудь|удали\s+из\s+памяти|забудь\s+что)\s*[,:]?\s*(.+)$",
    re.IGNORECASE | re.DOTALL,
)


@dataclass(frozen=True)
class MemoryCommand:
    action: Literal["remember", "forget_one", "forget_all"]
    text: str = ""


def parse_memory_command(raw: str) -> MemoryCommand | None:
    text = (raw or "").strip()
    if not text:
        return None
    if _FORGET_ALL.match(text):
        return MemoryCommand(action="forget_all")
    m = _REMEMBER.match(text)
    if m:
        note = " ".join(m.group(1).split()).strip(" .")
        if note:
            return MemoryCommand(action="remember", text=note)
    m = _FORGET_ONE.match(text)
    if m:
        note = " ".join(m.group(1).split()).strip(" .")
        if note and not note.lower().startswith("вс"):
            return MemoryCommand(action="forget_one", text=note)
    return None


async def list_memory_rows(
    session: AsyncSession, user_id: int, *, limit: int = MAX_MEMORIES
) -> list[tuple[int, str]]:
    rows = (
        await session.execute(
            select(NnCoachMemory)
            .where(NnCoachMemory.user_id == user_id)
            .order_by(NnCoachMemory.id.asc())
            .limit(limit)
        )
    ).scalars().all()
    return [(int(r.id), r.content) for r in rows]


async def list_memories(
    session: AsyncSession, user_id: int, *, limit: int = MAX_MEMORIES
) -> list[str]:
    return [c for _i, c in await list_memory_rows(session, user_id, limit=limit)]


async def memory_count(session: AsyncSession, user_id: int) -> int:
    result = await session.execute(
        select(func.count())
        .select_from(NnCoachMemory)
        .where(NnCoachMemory.user_id == user_id)
    )
    return int(result.scalar_one() or 0)


async def add_memory(session: AsyncSession, user_id: int, content: str) -> str:
    note = " ".join((content or "").split()).strip()
    if len(note) > MAX_MEMORY_LEN:
        note = note[: MAX_MEMORY_LEN - 1] + "…"
    existing = (
        await session.execute(
            select(NnCoachMemory)
            .where(NnCoachMemory.user_id == user_id)
            .order_by(NnCoachMemory.id.asc())
        )
    ).scalars().all()
    overflow = len(existing) + 1 - MAX_MEMORIES
    if overflow > 0:
        for row in existing[:overflow]:
            await session.delete(row)
    session.add(NnCoachMemory(user_id=user_id, content=note))
    await session.commit()
    return note


async def delete_memory(session: AsyncSession, user_id: int, memory_id: int) -> bool:
    row = await session.get(NnCoachMemory, memory_id)
    if row is None or int(row.user_id) != int(user_id):
        return False
    await session.delete(row)
    await session.commit()
    return True


async def clear_memories(session: AsyncSession, user_id: int) -> int:
    result = await session.execute(
        delete(NnCoachMemory).where(NnCoachMemory.user_id == user_id)
    )
    await session.commit()
    return int(result.rowcount or 0)


async def forget_memory_matching(
    session: AsyncSession, user_id: int, needle: str
) -> str | None:
    needle_l = " ".join((needle or "").lower().split())
    if not needle_l:
        return None
    rows = (
        await session.execute(
            select(NnCoachMemory)
            .where(NnCoachMemory.user_id == user_id)
            .order_by(NnCoachMemory.id.desc())
        )
    ).scalars().all()
    for row in rows:
        if needle_l in (row.content or "").lower():
            text = row.content
            await session.delete(row)
            await session.commit()
            return text
    return None
