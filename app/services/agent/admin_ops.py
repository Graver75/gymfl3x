"""Admin-chat mutation drafts: stage → confirm → apply."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    AdminOpDraft,
    Crew,
    CrewKind,
    CrewMember,
    NnCoachMemory,
    ProgramProposal,
    User,
)
from app.services.crew import (
    crew_ids_with_templates,
    get_crew,
    is_member,
    move_member,
    set_active_program,
    set_program_access,
)
from app.services.nn_dialog import clear_dialog
from app.services.nn_memory import MAX_MEMORIES, MAX_MEMORY_LEN
from app.services.agent.admin_bcast_ops import (
    BCAST_ACTIONS,
    BCAST_TITLES_RU,
    apply_bcast,
    preview_bcast,
)
from app.services.program_proposal import cancel_proposal_id, force_close_proposal

logger = logging.getLogger("gymflex.agent.admin_ops")

MUTATING_ACTIONS = frozenset(
    {
        "force_vote",
        "cancel_proposal",
        "move_member",
        "add_memory",
        "delete_memory",
        "clear_dialog",
        "program_edit",
        "program_access",
        "set_active_program",
        *BCAST_ACTIONS,
    }
)

ACTION_TITLES_RU: dict[str, str] = {
    "force_vote": "Форс-голосование",
    "cancel_proposal": "Снять предложение",
    "move_member": "Перенос между тусовками",
    "add_memory": "Добавить память",
    "delete_memory": "Удалить память",
    "clear_dialog": "Очистить диалог ИИ",
    "program_edit": "Правка программы",
    "program_access": "Доступ к программе",
    "set_active_program": "Активная программа",
    **BCAST_TITLES_RU,
}


async def discard_open_drafts(session: AsyncSession, admin_user_id: int) -> None:
    await session.execute(
        update(AdminOpDraft)
        .where(
            AdminOpDraft.admin_user_id == int(admin_user_id),
            AdminOpDraft.status == "open",
        )
        .values(status="discarded", closed_at=datetime.now(timezone.utc))
    )


async def stage_op(
    session: AsyncSession,
    *,
    admin_user_id: int,
    action: str,
    args: dict[str, Any],
    summary: str,
) -> AdminOpDraft:
    """Replace any open draft for this admin with a new staged op."""
    if action not in MUTATING_ACTIONS:
        raise ValueError(f"unknown action {action}")
    await discard_open_drafts(session, admin_user_id)
    row = AdminOpDraft(
        admin_user_id=int(admin_user_id),
        action=action,
        args_json=json.dumps(args, ensure_ascii=False, default=str),
        summary=(summary or "")[:400],
        status="open",
    )
    session.add(row)
    await session.flush()
    return row


async def get_open_draft(
    session: AsyncSession, admin_user_id: int
) -> AdminOpDraft | None:
    return (
        await session.execute(
            select(AdminOpDraft)
            .where(
                AdminOpDraft.admin_user_id == int(admin_user_id),
                AdminOpDraft.status == "open",
            )
            .order_by(AdminOpDraft.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def get_draft(session: AsyncSession, draft_id: int) -> AdminOpDraft | None:
    return await session.get(AdminOpDraft, int(draft_id))


def _parse_args(row: AdminOpDraft) -> dict[str, Any]:
    try:
        args = json.loads(row.args_json or "{}")
    except json.JSONDecodeError:
        args = {}
    return args if isinstance(args, dict) else {}


def _ba(before: str, after: str) -> str:
    from app import ui_copy as ui

    return (
        f"<b>Было</b>\n{ui.esc(before)}\n\n"
        f"<b>Станет</b>\n{ui.esc(after)}"
    )


async def format_op_draft_html(session: AsyncSession, row: AdminOpDraft) -> str:
    """Rich before→after card for any staged admin op."""
    from app import ui_copy as ui

    args = _parse_args(row)
    action = row.action
    title = ACTION_TITLES_RU.get(action, action)
    body = await _preview_body(session, action, args)
    if not body:
        body = ui.esc(row.summary or "—")
    return (
        f"{ui.b(f'Черновик #{int(row.id)}')} · {ui.esc(title)}\n\n"
        f"{body}\n\n"
        f"<i>Применить — выполнит. Отклонить — отменит черновик.</i>"
    )


async def _preview_body(
    session: AsyncSession, action: str, args: dict[str, Any]
) -> str:
    from app import ui_copy as ui

    try:
        if action == "program_edit":
            from app.services.program_diff_format import format_program_diff
            from app.services.program_proposal import compute_diff, snapshot_live

            crew_id = int(args["crew_id"])
            draft = args.get("draft")
            if not isinstance(draft, dict):
                return ""
            crew = await session.get(Crew, crew_id)
            live = await snapshot_live(session, crew_id)
            diff = compute_diff(live, draft)
            head = ui.b(f"Программа «{ui.esc(crew.name if crew else crew_id)}»")
            pretty = format_program_diff(diff, html=True)
            return f"{head}\n{pretty}" if pretty.strip() else head

        if action == "force_vote":
            pid = int(args["proposal_id"])
            accept = bool(args.get("accept"))
            p = await session.get(ProgramProposal, pid)
            status = p.status if p else "?"
            blurb = ((p.blurb or "")[:180] if p else "") or f"proposal #{pid}"
            after = (
                "принято и применено к программе"
                if accept
                else "отклонено, программа без изменений"
            )
            return _ba(
                f"Голосование #{pid} · статус «{status}»\n{blurb}",
                after,
            )

        if action == "cancel_proposal":
            pid = int(args["proposal_id"])
            reason = str(args.get("reason") or "Снято админом.")
            p = await session.get(ProgramProposal, pid)
            status = p.status if p else "?"
            return _ba(
                f"Предложение #{pid} · «{status}»",
                f"снято · {reason}",
            )

        if action == "move_member":
            uid = int(args["user_id"])
            src = int(args["from_crew_id"])
            dest_raw = args.get("to_crew_id")
            user = await session.get(User, uid)
            src_c = await get_crew(session, src)
            if dest_raw is None or str(dest_raw).lower() in {"", "solo", "null"}:
                dest_label = f"solo · {user.display_name if user else uid}"
            else:
                dest_c = await get_crew(session, int(dest_raw))
                dest_label = dest_c.name if dest_c else f"crew #{dest_raw}"
            name = user.display_name if user else f"#{uid}"
            return _ba(
                f"{name}\nв «{src_c.name if src_c else src}»",
                f"{name}\nв «{dest_label}» (активная)",
            )

        if action == "program_access":
            uid = int(args["user_id"])
            crew_id = int(args["crew_id"])
            enabled = bool(args.get("enabled"))
            if not enabled:
                make_active = False
            elif "make_active" not in args:
                make_active = True
            else:
                make_active = bool(args.get("make_active"))
            user = await session.get(User, uid)
            crew = await session.get(Crew, crew_id)
            name = user.display_name if user else f"#{uid}"
            cname = crew.name if crew else f"#{crew_id}"
            kind = str(getattr(crew.kind, "value", crew.kind) if crew else "?")
            member = await is_member(session, crew_id, uid) if user else False
            active = int(user.active_crew_id or 0) == crew_id if user else False
            before = (
                f"{name}\n«{cname}» ({kind}): "
                + ("есть доступ" if member else "нет доступа")
                + (", ★ активная" if active else "")
            )
            if enabled:
                after = f"{name}\n«{cname}» ({kind}): доступ выдан"
                if make_active:
                    after += ", ★ активная"
            else:
                after = f"{name}\n«{cname}» ({kind}): доступ снят"
            return _ba(before, after)

        if action == "set_active_program":
            uid = int(args["user_id"])
            crew_id = int(args["crew_id"])
            user = await session.get(User, uid)
            crew = await session.get(Crew, crew_id)
            name = user.display_name if user else f"#{uid}"
            cur = None
            if user and user.active_crew_id:
                cur = await session.get(Crew, int(user.active_crew_id))
            before = f"{name}\n★ {cur.name if cur else '—'}"
            after = f"{name}\n★ {crew.name if crew else crew_id}"
            return _ba(before, after)

        if action == "add_memory":
            uid = int(args["user_id"])
            note = str(args.get("text") or "")
            user = await session.get(User, uid)
            name = user.display_name if user else f"#{uid}"
            return _ba(
                f"{name}\n(запись не добавлена)",
                f"{name}\n+ «{note[:300]}»",
            )

        if action == "delete_memory":
            uid = int(args["user_id"])
            mid = int(args["memory_id"])
            user = await session.get(User, uid)
            mem = await session.get(NnCoachMemory, mid)
            name = user.display_name if user else f"#{uid}"
            text = (mem.content if mem else "")[:300]
            return _ba(
                f"{name}\n#{mid}: «{text}»",
                f"{name}\n#{mid} удалена",
            )

        if action == "clear_dialog":
            uid = int(args["user_id"])
            user = await session.get(User, uid)
            name = user.display_name if user else f"#{uid}"
            return _ba(
                f"{name}\nистория диалога ИИ сохранена",
                f"{name}\nистория диалога ИИ очищена",
            )

        if action in BCAST_ACTIONS:
            return await preview_bcast(session, action, args)
    except Exception:
        logger.debug("op draft preview failed action=%s", action, exc_info=True)
    return ""


async def apply_draft(
    session: AsyncSession,
    row: AdminOpDraft,
    *,
    bot: Any | None = None,
    origin_chat_id: int | None = None,
) -> dict[str, Any]:
    if row.status != "open":
        return {"ok": False, "error": f"Черновик уже «{row.status}»."}
    try:
        args = json.loads(row.args_json or "{}")
    except json.JSONDecodeError:
        args = {}
    if not isinstance(args, dict):
        args = {}

    action = row.action
    try:
        if action == "force_vote":
            result = await force_close_proposal(
                session,
                int(args["proposal_id"]),
                accept=bool(args.get("accept")),
                actor_user_id=int(row.admin_user_id),
                admin_label=str(args.get("admin_label") or "админ"),
            )
            if not result.get("ok"):
                return {"ok": False, "error": result.get("error") or "Не удалось."}
            if (
                bot is not None
                and result.get("group_chat_id")
                and result.get("group_message_id")
                and result.get("footer")
            ):
                try:
                    from app.handlers.proposal import _refresh_vote_message

                    prop = await session.get(ProgramProposal, int(args["proposal_id"]))
                    if prop is not None:
                        await _refresh_vote_message(
                            bot,
                            prop,
                            dict(result.get("votes") or {}),
                            result["footer"],
                        )
                except Exception:
                    logger.debug("force_vote refresh failed", exc_info=True)
            out = {
                "ok": True,
                "action": action,
                "status": result.get("status"),
                "message": (
                    "Предложение принято и применено."
                    if args.get("accept")
                    else "Предложение отклонено."
                ),
            }
        elif action == "cancel_proposal":
            reason = str(args.get("reason") or "Снято админом.")[:200]
            result = await cancel_proposal_id(
                session, int(args["proposal_id"]), reason=reason
            )
            if not result.get("ok"):
                return {"ok": False, "error": result.get("error") or "Не удалось."}
            if (
                bot is not None
                and result.get("group_chat_id")
                and result.get("group_message_id")
            ):
                try:
                    blurb = (result.get("blurb") or "").strip()
                    text = f"{blurb}\n\n—\n{reason}" if blurb else reason
                    await bot.edit_message_text(
                        text,
                        chat_id=int(result["group_chat_id"]),
                        message_id=int(result["group_message_id"]),
                        reply_markup=None,
                        parse_mode="HTML",
                    )
                except Exception:
                    logger.debug("cancel proposal msg failed", exc_info=True)
            out = {"ok": True, "action": action, "message": f"Предложение снято: {reason}"}
        elif action == "move_member":
            uid = int(args["user_id"])
            src = int(args["from_crew_id"])
            dest_raw = args.get("to_crew_id")
            dest: int | None
            if dest_raw is None or dest_raw == "" or str(dest_raw).lower() in {
                "solo",
                "null",
            }:
                dest = None
            else:
                dest = int(dest_raw)
            user = await session.get(User, uid)
            if user is None:
                return {"ok": False, "error": "Юзер не найден."}
            try:
                crew = await move_member(session, user, src, dest)
            except ValueError:
                return {"ok": False, "error": "Юзер не состоит в исходной тусовке."}
            except LookupError:
                return {"ok": False, "error": "Целевая тусовка не найдена."}
            out = {
                "ok": True,
                "action": action,
                "message": f"Перенесён в «{crew.name}» (crew_id={crew.id}).",
                "to_crew_id": int(crew.id),
            }
        elif action == "add_memory":
            uid = int(args["user_id"])
            note = " ".join(str(args.get("text") or "").split()).strip()
            if len(note) < 2:
                return {"ok": False, "error": "Пустой text."}
            if len(note) > MAX_MEMORY_LEN:
                note = note[: MAX_MEMORY_LEN - 1] + "…"
            existing = (
                await session.execute(
                    select(NnCoachMemory)
                    .where(NnCoachMemory.user_id == uid)
                    .order_by(NnCoachMemory.id.asc())
                )
            ).scalars().all()
            overflow = len(existing) + 1 - MAX_MEMORIES
            if overflow > 0:
                for old in existing[:overflow]:
                    await session.delete(old)
            mem = NnCoachMemory(user_id=uid, content=note)
            session.add(mem)
            await session.flush()
            out = {
                "ok": True,
                "action": action,
                "message": f"Память добавлена (#{mem.id}).",
                "memory_id": int(mem.id),
            }
        elif action == "delete_memory":
            uid = int(args["user_id"])
            mid = int(args["memory_id"])
            mem = await session.get(NnCoachMemory, mid)
            if mem is None or int(mem.user_id) != uid:
                return {"ok": False, "error": "Память не найдена."}
            await session.delete(mem)
            out = {"ok": True, "action": action, "message": f"Память #{mid} удалена."}
        elif action == "program_edit":
            from app.services.agent.admin_program_edit import program_sig
            from app.services.program_proposal import (
                apply_draft_dict,
                compute_diff,
                snapshot_live,
            )
            from app.services.program_update_notify import notify_program_updated

            crew_id = int(args["crew_id"])
            draft = args.get("draft")
            if not isinstance(draft, dict):
                return {"ok": False, "error": "Черновик программы пуст."}
            live = await snapshot_live(session, crew_id)
            if args.get("base_sig") and program_sig(live) != args["base_sig"]:
                return {
                    "ok": False,
                    "error": "Программа изменилась после черновика — подготовь заново.",
                }
            crew = await session.get(Crew, crew_id)
            diff = compute_diff(live, draft)
            await apply_draft_dict(
                session,
                crew_id,
                draft,
                int(row.admin_user_id),
                detail="админ-чат",
                upsert_custom_archive=False,
            )
            notice: dict[str, Any] | None = None
            kind = getattr(crew.kind, "value", crew.kind) if crew is not None else None
            if kind == CrewKind.group.value:
                admin_user = await session.get(User, int(row.admin_user_id))
                notice = await notify_program_updated(
                    bot,
                    session,
                    crew_id=crew_id,
                    crew_name=crew.name if crew is not None else None,
                    author_name=(
                        admin_user.display_name if admin_user is not None else None
                    ),
                    diff=diff,
                    origin_chat_id=origin_chat_id,
                )
            out = {
                "ok": True,
                "action": action,
                "message": "Программа тусовки обновлена.",
                "crew_id": crew_id,
                "notice_html": (notice or {}).get("text"),
                "notice_sent": bool((notice or {}).get("sent")),
                "notice_inplace": bool((notice or {}).get("inplace")),
            }
        elif action == "clear_dialog":
            uid = int(args["user_id"])
            n = await clear_dialog(session, uid, commit=False)
            out = {
                "ok": True,
                "action": action,
                "message": f"Диалог очищен ({n} реплик).",
                "deleted": n,
            }
        elif action == "program_access":
            uid = int(args["user_id"])
            crew_id = int(args["crew_id"])
            enabled = bool(args.get("enabled"))
            if not enabled:
                make_active = False
            elif "make_active" not in args:
                make_active = True
            else:
                make_active = bool(args.get("make_active"))
            user = await session.get(User, uid)
            crew = await session.get(Crew, crew_id)
            if user is None:
                return {"ok": False, "error": "Юзер не найден."}
            if crew is None:
                return {"ok": False, "error": "Программа не найдена."}
            if not enabled:
                total = int(
                    (
                        await session.execute(
                            select(func.count())
                            .select_from(CrewMember)
                            .where(CrewMember.user_id == uid)
                        )
                    ).scalar_one()
                    or 0
                )
                if await is_member(session, crew_id, uid) and total <= 1:
                    return {
                        "ok": False,
                        "error": "Это единственная программа — сначала выдай другую.",
                    }
            changed = await set_program_access(
                session, user, crew_id, enabled, make_active=make_active
            )
            activated = False
            warn = ""
            if enabled and make_active:
                activated = await set_active_program(session, user, crew_id)
                if activated:
                    filled = await crew_ids_with_templates(session, [crew_id])
                    if crew_id not in filled:
                        warn = (
                            " У программы нет дней — fix_active_crew может "
                            "вернуть группу при следующем заходе."
                        )
            if enabled:
                if not changed and not make_active:
                    msg = f"Уже есть доступ к «{crew.name}»."
                elif make_active and activated:
                    msg = f"Выдан доступ к «{crew.name}» и сделана активной.{warn}"
                elif make_active and not activated:
                    msg = f"Доступ к «{crew.name}» есть, но активировать не удалось."
                else:
                    msg = f"Выдан доступ к «{crew.name}» (crew_id={crew_id})."
            else:
                msg = (
                    f"Доступ к «{crew.name}» снят."
                    if changed
                    else f"Доступа к «{crew.name}» и так не было."
                )
            out = {
                "ok": True,
                "action": action,
                "message": msg,
                "changed": changed,
                "activated": activated,
                "crew_id": crew_id,
                "user_id": uid,
            }
        elif action == "set_active_program":
            uid = int(args["user_id"])
            crew_id = int(args["crew_id"])
            user = await session.get(User, uid)
            crew = await session.get(Crew, crew_id)
            if user is None:
                return {"ok": False, "error": "Юзер не найден."}
            if crew is None:
                return {"ok": False, "error": "Программа не найдена."}
            if not await is_member(session, crew_id, uid):
                return {"ok": False, "error": "Сначала выдай доступ к программе."}
            ok = await set_active_program(session, user, crew_id)
            if not ok:
                return {"ok": False, "error": "Не удалось сделать активной."}
            warn = ""
            filled = await crew_ids_with_templates(session, [crew_id])
            if crew_id not in filled:
                warn = (
                    " У программы нет дней — fix_active_crew может "
                    "вернуть группу при следующем заходе."
                )
            out = {
                "ok": True,
                "action": action,
                "message": f"Активная программа: «{crew.name}».{warn}",
                "crew_id": crew_id,
                "user_id": uid,
            }
        elif action in BCAST_ACTIONS:
            result = await apply_bcast(
                session,
                action=action,
                args=args,
                admin_user_id=int(row.admin_user_id),
                bot=bot,
            )
            if not result.get("ok"):
                return {"ok": False, "error": result.get("error") or "Не удалось."}
            out = {"ok": True, "action": action, **{k: v for k, v in result.items() if k != "ok"}}
        else:
            return {"ok": False, "error": f"Неизвестное действие: {action}"}
    except Exception as exc:
        logger.exception("admin op apply failed id=%s", row.id)
        try:
            await session.rollback()
        except Exception:
            logger.debug("admin op rollback after fail", exc_info=True)
        msg = str(exc).split("\n", 1)[0].strip()
        if len(msg) > 160:
            msg = msg[:157] + "…"
        return {"ok": False, "error": f"Не удалось применить: {msg}"}

    row.status = "applied"
    row.closed_at = datetime.now(timezone.utc)
    await session.flush()
    out["draft_id"] = int(row.id)
    return out


async def discard_draft(session: AsyncSession, row: AdminOpDraft) -> dict[str, Any]:
    if row.status != "open":
        return {"ok": False, "error": f"Черновик уже «{row.status}»."}
    row.status = "discarded"
    row.closed_at = datetime.now(timezone.utc)
    await session.flush()
    return {"ok": True, "draft_id": int(row.id), "message": "Черновик отклонён."}
