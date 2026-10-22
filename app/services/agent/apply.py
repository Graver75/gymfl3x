"""Apply / discard agent drafts; group → ProgramProposal vote."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from aiogram import Bot
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AgentDraft, CrewKind, ProgramProposal, User
from app.services.agent.drafts import base_dict, draft_dict, seed_dict
from app.services.crew import create_solo_program, get_crew, set_active_program
from app.services.program_proposal import (
    UPDATE_NOTE,
    active_group_for_crew,
    apply_draft_dict,
    cancel_open_proposals,
    compute_diff,
    crew_member_rows,
    diff_is_empty,
    dump_draft,
    fallback_blurb,
    load_proposal_votes,
    mark_votes_stale_on_amend,
    open_proposal,
    parse_draft,
    rebase_draft,
    refresh_voting_message,
    snapshot_live,
    touch,
    voters_from_members,
)

logger = logging.getLogger("gymflex.agent.apply")


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def apply_agent_draft(
    session: AsyncSession,
    draft: AgentDraft,
    user: User,
    *,
    bot: Bot | None = None,
) -> dict[str, Any]:
    """Apply submitted draft. Returns {ok, mode, message, proposal_id?}."""
    if draft.status not in {"open", "submitted"}:
        return {"ok": False, "message": "Черновик уже закрыт."}
    data = draft_dict(draft)
    base = base_dict(draft)
    diff = compute_diff(base, data)
    if draft.crew_id is not None and diff_is_empty(diff):
        draft.status = "discarded"
        draft.updated_at = _now()
        return {"ok": False, "message": "Нет изменений."}
    if not (data.get("templates") or []):
        return {"ok": False, "message": "Черновик пустой."}

    crew_id = draft.crew_id
    if crew_id is None:
        name = draft.new_name or "Моя программа"
        crew = await create_solo_program(session, user, name)
        crew_id = crew.id
        draft.crew_id = crew_id
        await apply_draft_dict(
            session,
            crew_id,
            data,
            user.id,
            detail=f"agent.new:{draft.id}",
        )
        draft.status = "applied"
        draft.updated_at = _now()
        return {
            "ok": True,
            "mode": "new_solo",
            "crew_id": crew_id,
            "message": f"Программа «{crew.name}» создана и активна.",
            "diff": diff,
        }

    crew = await get_crew(session, crew_id)
    if crew is None:
        return {"ok": False, "message": "Программа не найдена."}

    kind = getattr(crew.kind, "value", crew.kind)
    if kind == CrewKind.group.value:
        from app.services.program_vote import is_program_vote_enabled

        if await is_program_vote_enabled(session):
            return await _apply_group_vote(
                session,
                draft,
                user,
                crew_id=crew_id,
                crew_name=crew.name,
                data=data,
                base=base,
                bot=bot,
            )
        return await _apply_group_direct(
            session,
            draft,
            user,
            crew_id=crew_id,
            crew_name=crew.name,
            data=data,
            base=base,
            bot=bot,
        )

    # solo existing
    await apply_draft_dict(
        session,
        crew_id,
        data,
        user.id,
        detail=f"agent.apply:{draft.id}",
        base=base,
    )
    await set_active_program(session, user, crew_id)
    draft.status = "applied"
    draft.updated_at = _now()
    return {
        "ok": True,
        "mode": "solo",
        "crew_id": crew_id,
        "message": "Программа обновлена.",
        "diff": diff,
    }


async def _apply_group_direct(
    session: AsyncSession,
    draft: AgentDraft,
    user: User,
    *,
    crew_id: int,
    crew_name: str,
    data: dict[str, Any],
    base: dict[str, Any],
    bot: Bot | None,
) -> dict[str, Any]:
    """Apply crew program immediately (voting disabled). Notify group chat if linked."""
    diff = compute_diff(base, data)
    if diff_is_empty(diff):
        draft.status = "discarded"
        draft.updated_at = _now()
        return {"ok": False, "message": "Нет изменений."}

    await cancel_open_proposals(
        session,
        crew_id,
        bot=bot,
        reason="Снято — голосования выкл., программа применена сразу.",
    )
    await apply_draft_dict(
        session,
        crew_id,
        data,
        user.id,
        detail=f"agent.apply_direct:{draft.id}",
        base=base,
    )
    draft.status = "applied"
    draft.updated_at = _now()

    chat = await active_group_for_crew(session, crew_id)
    if chat is not None and bot is not None:
        try:
            from app.handlers.agent import format_agent_diff_html
            from app import ui_copy as ui

            who = ui.esc(user.display_name or user.short_code or f"#{user.id}")
            body = format_agent_diff_html(diff) or "Программа обновлена."
            await bot.send_message(
                int(chat.chat_id),
                f"{ui.ICO_DONE} <b>Программа «{ui.esc(crew_name)}» обновлена</b>\n"
                f"Автор: {who}\n\n{body}",
                parse_mode="HTML",
            )
        except Exception:
            logger.exception("group direct-apply notify failed crew=%s", crew_id)

    return {
        "ok": True,
        "mode": "group_direct",
        "crew_id": crew_id,
        "message": "Программа тусовки обновлена.",
        "diff": diff,
    }


async def _apply_group_vote(
    session: AsyncSession,
    draft: AgentDraft,
    user: User,
    *,
    crew_id: int,
    crew_name: str,
    data: dict[str, Any],
    base: dict[str, Any],
    bot: Bot | None,
) -> dict[str, Any]:
    """Send or amend the single open vote message; rebase + stale yes votes."""
    members = await crew_member_rows(session, crew_id)
    voters = voters_from_members(members)
    if not voters:
        return {"ok": False, "message": "В тусовке некому голосовать."}

    chat = await active_group_for_crew(session, crew_id)
    if chat is None or bot is None:
        draft.status = "discarded"
        draft.updated_at = _now()
        return {
            "ok": False,
            "message": "Нет активного чата тусовки — некуда отправить голосование.",
        }

    existing = await open_proposal(session, crew_id)
    can_amend = (
        existing is not None
        and existing.status == "voting"
        and existing.group_chat_id is not None
        and existing.group_message_id is not None
    )

    if can_amend:
        assert existing is not None
        await cancel_open_proposals(
            session,
            crew_id,
            bot=bot,
            reason="Снято — правки собраны в одно голосование.",
            except_ids={int(existing.id)},
        )
        current = parse_draft(existing.draft_json)
        seed_raw = getattr(draft, "seed_json", None)
        if seed_raw and str(seed_raw).strip():
            seed = seed_dict(draft)
            merged = rebase_draft(seed, data, current)
        else:
            merged = data
        live = await snapshot_live(session, crew_id)
        diff = compute_diff(live, merged)
        if diff_is_empty(diff):
            draft.status = "discarded"
            draft.updated_at = _now()
            return {"ok": False, "message": "Нет изменений относительно живой программы."}
        blurb = fallback_blurb(crew_name, diff)
        existing.draft_json = dump_draft(merged)
        existing.diff_json = json.dumps(diff, ensure_ascii=False)
        existing.blurb = blurb
        existing.author_user_id = user.id
        existing.voter_ids_json = json.dumps(voters, ensure_ascii=False)
        touch(existing)

        stats = await mark_votes_stale_on_amend(session, int(existing.id))
        votes = await load_proposal_votes(session, int(existing.id))
        allowed = {int(v["id"]) for v in voters}
        votes = {uid: choice for uid, choice in votes.items() if uid in allowed}

        note = UPDATE_NOTE if (stats.get("stale") or stats.get("cleared_no")) else None
        await refresh_voting_message(bot, existing, votes=votes, note=note)

        draft.status = "applied"
        draft.updated_at = _now()
        stale_n = int(stats.get("stale") or 0)
        return {
            "ok": True,
            "mode": "group_vote_amend",
            "proposal_id": int(existing.id),
            "message": (
                "Голосование обновлено — прошлые «Да» нужно подтвердить."
                if stale_n
                else "Голосование обновлено в том же сообщении."
            ),
            "diff": diff,
            "votes_kept": stale_n,
            "votes_stale": stale_n,
        }

    # Fresh vote card — supersede any leftover draft-only rows
    diff = compute_diff(base, data)
    blurb = fallback_blurb(crew_name, diff)
    await cancel_open_proposals(
        session,
        crew_id,
        bot=bot,
        reason="Голосование снято — есть новый черновик.",
    )
    proposal = ProgramProposal(
        crew_id=crew_id,
        author_user_id=user.id,
        status="draft",
        draft_json=dump_draft(data),
        diff_json=json.dumps(diff, ensure_ascii=False),
    )
    session.add(proposal)
    await session.flush()
    proposal.blurb = blurb
    touch(proposal)

    from app.handlers.proposal import render_post
    from app.keyboards import proposal_vote_kb

    post = render_post(blurb, voters, {})
    try:
        sent = await bot.send_message(
            chat.chat_id,
            post,
            reply_markup=proposal_vote_kb(proposal.id),
            parse_mode="HTML",
        )
    except Exception:
        logger.exception("agent proposal group send failed")
        return {"ok": False, "message": "Не смог написать в чат тусовки."}

    proposal.status = "voting"
    proposal.group_chat_id = chat.chat_id
    proposal.group_message_id = sent.message_id
    proposal.voter_ids_json = json.dumps(voters, ensure_ascii=False)
    touch(proposal)
    draft.status = "applied"
    draft.updated_at = _now()
    return {
        "ok": True,
        "mode": "group_vote",
        "proposal_id": proposal.id,
        "message": "Отправлено на голосование в тусовку.",
        "diff": diff,
    }


async def discard_agent_draft(session: AsyncSession, draft: AgentDraft) -> None:
    draft.status = "discarded"
    draft.updated_at = _now()
