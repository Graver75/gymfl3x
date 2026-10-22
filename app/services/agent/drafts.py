"""AgentDraft CRUD helpers."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AgentDraft
from app.services.program_proposal import dump_draft, empty_schedule, parse_draft, snapshot_live


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def get_open_draft(session: AsyncSession, user_id: int) -> AgentDraft | None:
    q = (
        select(AgentDraft)
        .where(
            AgentDraft.user_id == user_id,
            AgentDraft.status.in_(("open", "submitted")),
        )
        .order_by(AgentDraft.id.desc())
        .limit(1)
    )
    return (await session.execute(q)).scalar_one_or_none()


async def discard_open_drafts(session: AsyncSession, user_id: int) -> int:
    result = await session.execute(
        update(AgentDraft)
        .where(
            AgentDraft.user_id == user_id,
            AgentDraft.status.in_(("open", "submitted")),
        )
        .values(status="discarded", updated_at=_now())
    )
    return int(result.rowcount or 0)


async def open_draft_for_crew(
    session: AsyncSession,
    user_id: int,
    crew_id: int,
) -> AgentDraft:
    """Open draft from live program.

    If the crew already has an open voting proposal, continue FROM that pending
    draft (so «замени X на Y» amends the vote, not the old live program).
    base_json stays the live snapshot so the new diff is still vs reality.
    seed_json records the starting draft for concurrent-amend rebase.
    """
    await discard_open_drafts(session, user_id)
    live = await snapshot_live(session, crew_id)
    from app.services.program_proposal import open_proposal, parse_draft

    pending = await open_proposal(session, crew_id)
    if pending is not None and (pending.draft_json or "").strip():
        starting = parse_draft(pending.draft_json)
    else:
        starting = live
    seed = dump_draft(starting)
    row = AgentDraft(
        user_id=user_id,
        crew_id=crew_id,
        new_name=None,
        draft_json=seed,
        base_json=dump_draft(live),
        seed_json=seed,
        status="open",
        updated_at=_now(),
    )
    session.add(row)
    await session.flush()
    return row


async def open_draft_new_program(
    session: AsyncSession,
    user_id: int,
    name: str,
) -> AgentDraft:
    await discard_open_drafts(session, user_id)
    empty: dict[str, Any] = {"templates": [], "schedule": empty_schedule()}
    seed = dump_draft(empty)
    row = AgentDraft(
        user_id=user_id,
        crew_id=None,
        new_name=(name or "Моя программа")[:128],
        draft_json=seed,
        base_json=seed,
        seed_json=seed,
        status="open",
        updated_at=_now(),
    )
    session.add(row)
    await session.flush()
    return row


def draft_dict(row: AgentDraft) -> dict[str, Any]:
    return parse_draft(row.draft_json)


def base_dict(row: AgentDraft) -> dict[str, Any]:
    return parse_draft(row.base_json)


def seed_dict(row: AgentDraft) -> dict[str, Any]:
    raw = getattr(row, "seed_json", None)
    if raw and str(raw).strip():
        return parse_draft(raw)
    # Legacy drafts: treat current open starting point as unknown → use draft
    return parse_draft(row.draft_json)


def save_draft_dict(row: AgentDraft, data: dict[str, Any]) -> None:
    row.draft_json = dump_draft(data)
    row.updated_at = _now()
