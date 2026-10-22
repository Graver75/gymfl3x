"""Ping group voters still waiting 24h after package update."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from aiogram import Bot
from sqlalchemy import select

from app.config import Settings
from app.db.models import ProgramProposal, ProgramProposalVote, RecapSent
from app.db.session import SessionLocal
from app.handlers.proposal import _voters
from app.services.program_proposal import load_proposal_votes

logger = logging.getLogger("gymflex.agent.vote_ping")

def _ping_kind(proposal_id: int) -> str:
    # RecapSent.kind is VARCHAR(32)
    return f"vp:{int(proposal_id)}"[:32]


async def ping_stale_votes(bot: Bot, settings: Settings) -> None:
    """Hourly: for voting proposals updated ≥24h ago, nudge waiting names."""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    async with SessionLocal() as session:
        rows = list(
            (
                await session.execute(
                    select(ProgramProposal).where(
                        ProgramProposal.status == "voting",
                        ProgramProposal.group_chat_id.is_not(None),
                        ProgramProposal.group_message_id.is_not(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        for prop in rows:
            touched = prop.updated_at or prop.created_at
            if touched is None:
                continue
            if touched.tzinfo is None:
                touched = touched.replace(tzinfo=timezone.utc)
            if touched > cutoff:
                continue
            chat_id = int(prop.group_chat_id)
            day = touched.date()
            already = (
                await session.execute(
                    select(RecapSent).where(
                        RecapSent.chat_id == chat_id,
                        RecapSent.recap_date == day,
                        RecapSent.kind == _ping_kind(int(prop.id)),
                    )
                )
            ).scalar_one_or_none()
            if already:
                continue
            votes = await load_proposal_votes(session, int(prop.id))
            voters = _voters(prop.voter_ids_json)
            waiting = [
                v["name"]
                for v in voters
                if votes.get(int(v["id"])) not in {"yes", "no"}
            ]
            if not waiting:
                continue
            names = ", ".join(waiting[:8])
            if len(waiting) > 8:
                names += f" и ещё {len(waiting) - 8}"
            text = (
                f"🗳 Голосование по программе всё ещё открыто.\n"
                f"Ждём: {names}.\n"
                f"Нажмите «Да» или «Нет» в карточке выше."
            )
            try:
                await bot.send_message(
                    chat_id,
                    text,
                    reply_to_message_id=int(prop.group_message_id),
                )
            except Exception:
                logger.debug("vote ping failed proposal=%s", prop.id, exc_info=True)
                try:
                    await bot.send_message(chat_id, text)
                except Exception:
                    logger.debug("vote ping plain failed", exc_info=True)
                    continue
            session.add(
                RecapSent(
                    chat_id=chat_id,
                    recap_date=day,
                    kind=_ping_kind(int(prop.id)),
                )
            )
            await session.commit()
            logger.info("vote ping sent proposal=%s waiting=%s", prop.id, len(waiting))
