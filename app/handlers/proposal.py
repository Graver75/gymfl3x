"""Program-change drafts, author preview, and crew yes/no vote."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app import ui_copy as ui
from app.db.models import Crew, ExerciseArchive, ProgramProposal, ProgramProposalVote, User
from app.db.session import SessionLocal
from app.filters import PrivateChat
from app.keyboards import (
    admin_menu_kb,
    admin_proposal_detail_kb,
    admin_proposals_kb,
    program_advice_kb,
    proposal_cancel_kb,
    proposal_day_kb,
    proposal_delete_kb,
    proposal_exercise_kb,
    proposal_exists_kb,
    proposal_home_kb,
    proposal_preview_kb,
    proposal_schedule_kb,
    proposal_template_kb,
    proposal_vote_kb,
)
from app.services.program_proposal import (
    WEEKDAY_FULL,
    WEEKDAY_SHORT,
    active_group_for_crew,
    add_exercise,
    add_template,
    apply_draft,
    can_offer_change,
    compose_blurb,
    compute_diff,
    crew_member_rows,
    delete_exercise,
    delete_template,
    diff_is_empty,
    dump_draft,
    fallback_blurb,
    open_proposal,
    parse_draft,
    parse_targets,
    rename_exercise,
    rename_template,
    set_day,
    set_targets,
    snapshot_live,
    template_by_key,
    template_name,
    touch,
)
from app.services.telegram_safe import is_benign_telegram_error, safe_edit_text
from app.services.users import can_open_admin, get_or_create_user
from app.states import ProposalSG

logger = logging.getLogger("gymflex.proposal")

router = Router(name="proposal")
priv = Router()
priv.message.filter(PrivateChat())
priv.callback_query.filter(PrivateChat())
grp = Router()
router.include_router(priv)
router.include_router(grp)

_send_lock: set[int] = set()

STATUS_RU = {
    "draft": "черновик",
    "voting": "голосование",
    "accepted": "принято",
    "rejected": "не принято",
    "cancelled": "отменено",
    "closing": "закрывается",
}


def _clip(text: str, limit: int = 4000) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _voters(raw: str | None) -> list[dict]:
    try:
        data = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    out = []
    for item in data:
        if isinstance(item, dict) and item.get("id") is not None:
            out.append({"id": int(item["id"]), "name": str(item.get("name") or "участник")})
    return out


def roster_html(voters: list[dict], votes: dict[int, str]) -> str:
    yes, no, waiting = [], [], []
    for voter in voters:
        name = ui.esc(voter["name"])
        choice = votes.get(int(voter["id"]))
        if choice == "yes":
            yes.append(name)
        elif choice == "no":
            no.append(name)
        else:
            waiting.append(name)

    def fmt(items: list[str]) -> str:
        return ", ".join(items) if items else "—"

    return (
        f"✅ Да: {fmt(yes)}\n"
        f"❌ Нет: {fmt(no)}\n"
        f"⏳ Ещё не нажали: {fmt(waiting)}"
    )


def render_post(blurb: str, voters: list[dict], votes: dict[int, str], footer: str | None = None) -> str:
    parts = [ui.coach_html(blurb).strip(), "", roster_html(voters, votes)]
    if footer:
        parts.extend(["", footer])
    return _clip("\n".join(parts))


def render_home(draft: dict, crew_name: str) -> str:
    lines = [
        f"🗳 {ui.b('Черновик программы')}",
        f"Тусовка: {ui.b(crew_name)}",
        "<i>Живая программа не меняется, пока вся тусовка не нажмёт «Да».</i>",
        "",
        ui.b("Шаблоны"),
    ]
    templates = draft.get("templates") or []
    if not templates:
        lines.append("· пока пусто")
    for i, tpl in enumerate(templates, 1):
        n = len(tpl.get("exercises") or [])
        lines.append(f"{i}. {ui.esc(tpl.get('name') or 'шаблон')} — {n} упр.")
    lines.append("")
    lines.append(ui.b("График"))
    for i in range(7):
        key = (draft.get("schedule") or {}).get(str(i))
        lines.append(f"{WEEKDAY_SHORT[i]} — {ui.esc(template_name(draft, key))}")
    return _clip("\n".join(lines))


def render_template(draft: dict, ti: int) -> str:
    tpl = draft["templates"][ti]
    lines = [ui.b(tpl.get("name") or "Шаблон"), ""]
    exercises = tpl.get("exercises") or []
    if not exercises:
        lines.append("Упражнений пока нет.")
    for i, ex in enumerate(exercises, 1):
        step = float(ex.get("weight_step") or 2.5)
        lines.append(
            f"{i}. {ui.esc(ex.get('name'))} — "
            f"{int(ex.get('target_sets') or 0)}×"
            f"{int(ex.get('target_reps_min') or 0)}-"
            f"{int(ex.get('target_reps_max') or 0)}, шаг {step:g} кг"
        )
    return _clip("\n".join(lines))


def render_exercise(draft: dict, ti: int, ei: int) -> str:
    tpl = draft["templates"][ti]
    ex = tpl["exercises"][ei]
    step = float(ex.get("weight_step") or 2.5)
    return _clip(
        "\n".join(
            [
                ui.b(ex.get("name") or "Упражнение"),
                ui.esc(tpl.get("name") or ""),
                "",
                (
                    f"{int(ex.get('target_sets') or 0)}×"
                    f"{int(ex.get('target_reps_min') or 0)}-"
                    f"{int(ex.get('target_reps_max') or 0)}, шаг {step:g} кг"
                ),
            ]
        )
    )


def render_schedule(draft: dict) -> str:
    lines = [ui.b("График недели"), "<i>Нажми день — назначить шаблон или отдых.</i>", ""]
    for i in range(7):
        key = (draft.get("schedule") or {}).get(str(i))
        lines.append(f"{WEEKDAY_FULL[i].capitalize()} — {ui.esc(template_name(draft, key))}")
    return _clip("\n".join(lines))


def diff_summary_html(diff: dict) -> str:
    lines = diff.get("lines") or []
    if not lines:
        return "Отличий нет."
    body = "\n".join(f"· {ui.esc(line)}" for line in lines[:30])
    if len(lines) > 30:
        body += f"\n· и ещё {len(lines) - 30}"
    return body


async def _remember(state: FSMContext, message: Message) -> None:
    await state.update_data(chat_id=message.chat.id, message_id=message.message_id)



async def _edit_ids(bot: Bot, chat_id, message_id, text: str, markup) -> None:
    if chat_id and message_id:
        try:
            await bot.edit_message_text(
                text,
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=markup,
            )
            return
        except TelegramBadRequest as exc:
            if is_benign_telegram_error(exc):
                return
            logger.warning("proposal edit failed: %s", exc)
    if chat_id:
        await bot.send_message(chat_id, text, reply_markup=markup)


async def _edit_stored(bot: Bot, state: FSMContext, text: str, markup) -> None:
    data = await state.get_data()
    chat_id = data.get("chat_id")
    message_id = data.get("message_id")
    if chat_id and message_id:
        try:
            await bot.edit_message_text(
                text,
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=markup,
            )
            return
        except TelegramBadRequest as exc:
            if is_benign_telegram_error(exc):
                return
            logger.warning("proposal edit failed: %s", exc)
    await bot.send_message(chat_id or 0, text, reply_markup=markup)


async def _load_user(session, telegram_id: int, name: str) -> User:
    from app.services.crew import fix_active_crew

    user = await get_or_create_user(session, telegram_id, name)
    await fix_active_crew(session, user)
    await session.commit()
    return user


async def _author_draft(session, pid: int, user_id: int) -> tuple[ProgramProposal | None, str | None]:
    row = await session.get(ProgramProposal, pid)
    if row is None or row.author_user_id != user_id:
        return None, "Это не твой черновик"
    if row.status != "draft":
        return None, "Черновик уже закрыт"
    return row, None


async def _crew_name(session, crew_id: int) -> str:
    crew = await session.get(Crew, crew_id)
    return crew.name if crew else "Тусовка"


async def _home_view(session, proposal: ProgramProposal):
    draft = parse_draft(proposal.draft_json)
    live = await snapshot_live(session, proposal.crew_id)
    diff = compute_diff(live, draft)
    names = [str(t.get("name") or "шаблон") for t in draft["templates"]]
    text = render_home(draft, await _crew_name(session, proposal.crew_id))
    kb = proposal_home_kb(proposal.id, names, can_submit=not diff_is_empty(diff))
    return text, kb, draft, diff


@priv.callback_query(F.data == "prop:start")
async def prop_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    await state.clear()
    async with SessionLocal() as session:
        user = await _load_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        crew_id = user.active_crew_id
        if not await can_offer_change(session, crew_id):
            await callback.answer("Для этой тусовки кнопка недоступна", show_alert=True)
            return
        existing = await open_proposal(session, int(crew_id))
        if existing is not None:
            if existing.author_user_id == user.id and existing.status == "draft":
                text = (
                    f"{ui.b('Черновик уже есть')}\n"
                    "Ты его автор — можно продолжить или отменить."
                )
                kb = proposal_exists_kb(existing.id)
            elif existing.author_user_id == user.id:
                text = (
                    f"{ui.b('Голосование уже в тусовке')}\n"
                    "Черновик закрыт, пока все не нажмут."
                )
                kb = program_advice_kb()
            else:
                text = (
                    f"{ui.b('Согласование уже идёт')}\n"
                    "Дождись, пока тусовка решит. Новый черновик пока нельзя открыть."
                )
                kb = program_advice_kb()
            await safe_edit_text(callback.message, text, reply_markup=kb)
            await callback.answer()
            return
        live = await snapshot_live(session, int(crew_id))
        proposal = ProgramProposal(
            crew_id=int(crew_id),
            author_user_id=user.id,
            status="draft",
            draft_json=dump_draft(live),
        )
        touch(proposal)
        session.add(proposal)
        await session.commit()
        await session.refresh(proposal)
        text, kb, _draft, _diff = await _home_view(session, proposal)
    await safe_edit_text(callback.message, text, reply_markup=kb)
    await callback.answer()


@priv.callback_query(F.data.regexp(r"^prop:c:\d+$"))
async def prop_continue(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    await state.clear()
    pid = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нельзя открыть", show_alert=True)
            return
        text, kb, _d, _diff = await _home_view(session, row)
    await safe_edit_text(callback.message, text, reply_markup=kb)
    await callback.answer()


@priv.callback_query(F.data.regexp(r"^prop:h:\d+$"))
async def prop_home(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    await state.clear()
    pid = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нельзя открыть", show_alert=True)
            return
        text, kb, _d, _diff = await _home_view(session, row)
    await safe_edit_text(callback.message, text, reply_markup=kb)
    await callback.answer()


@priv.callback_query(F.data.regexp(r"^prop:x:\d+$"))
async def prop_cancel_ask(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    await state.clear()
    pid = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нельзя отменить", show_alert=True)
            return
    await safe_edit_text(
        callback.message,
        f"{ui.b('Отменить черновик?')}\nЖивая программа не изменится.",
        reply_markup=proposal_cancel_kb(pid),
    )
    await callback.answer()


@priv.callback_query(F.data.regexp(r"^prop:xy:\d+$"))
async def prop_cancel_yes(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    await state.clear()
    pid = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нельзя отменить", show_alert=True)
            return
        row.status = "cancelled"
        row.closed_at = datetime.now(timezone.utc)
        touch(row)
        await session.commit()
    await safe_edit_text(
        callback.message,
        "Черновик отменён. Живая программа не менялась.",
        reply_markup=program_advice_kb(),
    )
    await callback.answer("Отменено")


@priv.callback_query(F.data.regexp(r"^prop:t:\d+:\d+$"))
async def prop_template(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    await state.clear()
    parts = callback.data.split(":")
    pid_s = parts[-2]
    ti_s = parts[-1]
    pid, ti = int(pid_s), int(ti_s)
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нет черновика", show_alert=True)
            return
        draft = parse_draft(row.draft_json)
        if ti < 0 or ti >= len(draft["templates"]):
            await callback.answer("Нет такого шаблона", show_alert=True)
            return
        names = [str(ex.get("name") or "упр.") for ex in draft["templates"][ti].get("exercises") or []]
        text = render_template(draft, ti)
        kb = proposal_template_kb(pid, ti, names)
    await safe_edit_text(callback.message, text, reply_markup=kb)
    await callback.answer()


@priv.callback_query(F.data.regexp(r"^prop:nt:\d+$"))
async def prop_new_template(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    pid = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нет черновика", show_alert=True)
            return
    await state.set_state(ProposalSG.template_name)
    await state.update_data(proposal_id=pid, mode="new", ti=None)
    await _remember(state, callback.message)
    await callback.message.answer("Название нового шаблона, например «День спины»:")
    await callback.answer()


@priv.callback_query(F.data.regexp(r"^prop:rt:\d+:\d+$"))
async def prop_rename_template(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    parts = callback.data.split(":")
    pid_s = parts[-2]
    ti_s = parts[-1]
    pid, ti = int(pid_s), int(ti_s)
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нет черновика", show_alert=True)
            return
    await state.set_state(ProposalSG.template_name)
    await state.update_data(proposal_id=pid, mode="rename", ti=ti)
    await _remember(state, callback.message)
    await callback.message.answer("Новое название шаблона:")
    await callback.answer()


@priv.message(ProposalSG.template_name)
async def prop_template_name_msg(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.from_user is None:
        return
    name = (message.text or "").strip()
    data = await state.get_data()
    pid = int(data.get("proposal_id") or 0)
    mode = data.get("mode")
    ti = data.get("ti")
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, message.from_user.id, message.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await state.clear()
            await message.answer(err or "Черновик закрыт.")
            return
        draft = parse_draft(row.draft_json)
        if mode == "rename":
            fail = rename_template(draft, int(ti), name)
        else:
            fail = add_template(draft, name)
        if fail:
            await message.answer(fail)
            return
        row.draft_json = dump_draft(draft)
        touch(row)
        await session.commit()
        if mode == "rename":
            text = render_template(draft, int(ti))
            names = [str(ex.get("name") or "упр.") for ex in draft["templates"][int(ti)].get("exercises") or []]
            kb = proposal_template_kb(pid, int(ti), names)
        else:
            text, kb, _d, _diff = await _home_view(session, row)
    chat_id = data.get("chat_id")
    message_id = data.get("message_id")
    await state.clear()
    await _edit_ids(bot, chat_id, message_id, text, kb)
    await message.answer("Записал в черновик.")


@priv.callback_query(F.data.regexp(r"^prop:dt:\d+:\d+$"))
async def prop_del_tpl_ask(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    await state.clear()
    parts = callback.data.split(":")
    pid_s = parts[-2]
    ti_s = parts[-1]
    pid, ti = int(pid_s), int(ti_s)
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нет черновика", show_alert=True)
            return
        draft = parse_draft(row.draft_json)
        if ti < 0 or ti >= len(draft["templates"]):
            await callback.answer("Нет такого шаблона", show_alert=True)
            return
        name = draft["templates"][ti].get("name") or "шаблон"
    await safe_edit_text(
        callback.message,
        f"Удалить шаблон «{ui.esc(name)}» из черновика?\nЖивая программа пока не меняется.",
        reply_markup=proposal_delete_kb(f"prop:dty:{pid}:{ti}", f"prop:t:{pid}:{ti}"),
    )
    await callback.answer()


@priv.callback_query(F.data.regexp(r"^prop:dty:\d+:\d+$"))
async def prop_del_tpl_yes(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    await state.clear()
    parts = callback.data.split(":")
    pid_s = parts[-2]
    ti_s = parts[-1]
    pid, ti = int(pid_s), int(ti_s)
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нет черновика", show_alert=True)
            return
        draft = parse_draft(row.draft_json)
        fail = delete_template(draft, ti)
        if fail:
            await callback.answer(fail, show_alert=True)
            return
        row.draft_json = dump_draft(draft)
        touch(row)
        await session.commit()
        text, kb, _d, _diff = await _home_view(session, row)
    await safe_edit_text(callback.message, text, reply_markup=kb)
    await callback.answer("Удалено из черновика")


@priv.callback_query(F.data.regexp(r"^prop:e:\d+:\d+:\d+$"))
async def prop_exercise(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    await state.clear()
    parts = callback.data.split(":")
    pid_s = parts[-3]
    ti_s = parts[-2]
    ei_s = parts[-1]
    pid, ti, ei = int(pid_s), int(ti_s), int(ei_s)
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нет черновика", show_alert=True)
            return
        draft = parse_draft(row.draft_json)
        exercises = (draft["templates"][ti].get("exercises") if 0 <= ti < len(draft["templates"]) else None)
        if exercises is None or not (0 <= ei < len(exercises)):
            await callback.answer("Нет такого упражнения", show_alert=True)
            return
        text = render_exercise(draft, ti, ei)
    await safe_edit_text(callback.message, text, reply_markup=proposal_exercise_kb(pid, ti, ei))
    await callback.answer()


def _add_pool_text() -> str:
    return (
        f"➕ {ui.b('Добавить упражнение')}\n\n"
        "Сфоткай тренажёр, возьми из своих/архива или заведи новое.\n"
        "<i>В черновик шаблона · живая программа не меняется.</i>"
    )


def _add_pool_kb(pid: int, ti: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=ui.BTN_REPLACE_POOL, callback_data=f"prop:pool:{pid}:{ti}")],
            [InlineKeyboardButton(text=ui.BTN_REPLACE_NEW, callback_data=f"prop:own:{pid}:{ti}")],
            [InlineKeyboardButton(text=ui.BTN_REPLACE_PHOTO, callback_data=f"prop:ph:{pid}:{ti}")],
            [InlineKeyboardButton(text=ui.BTN_BACK, callback_data=f"prop:t:{pid}:{ti}")],
        ]
    )


def _pool_list_kb(pid: int, ti: int, candidates: list, page: int) -> InlineKeyboardMarkup:
    from app.services.exercise_replace import candidate_button_label

    page_size = 8
    start = page * page_size
    chunk = candidates[start : start + page_size]
    rows = [
        [
            InlineKeyboardButton(
                text=candidate_button_label(c),
                callback_data=f"prop:pk:{pid}:{ti}:{c.archive.id}",
            )
        ]
        for c in chunk
    ]
    pages = max(1, (len(candidates) + page_size - 1) // page_size) if candidates else 1
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text=ui.ICO_PREV, callback_data=f"prop:pp:{pid}:{ti}:{page - 1}"))
    if pages > 1:
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="adm:noop"))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton(text=ui.ICO_NEXT, callback_data=f"prop:pp:{pid}:{ti}:{page + 1}"))
    if nav:
        rows.append(nav)
    if not chunk:
        rows.append([InlineKeyboardButton(text="Пусто", callback_data="adm:noop")])
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data=f"prop:ne:{pid}:{ti}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _draft_pool(session, user, draft: dict, ti: int):
    from app.data.muscle_groups import parse_muscle_groups
    from app.services.archive import list_archive_visible, name_key
    from app.services.exercise_replace import ReplaceCandidate, muscle_diff

    exclude = {
        name_key(ex.get("name") or "")
        for ex in (draft["templates"][ti].get("exercises") or [])
    }
    items = await list_archive_visible(
        session,
        viewer_user_id=user.id,
        crew_id=user.active_crew_id,
        prefer_personal=True,
    )
    candidates = []
    for item in items:
        if name_key(item.name) in exclude:
            continue
        cand_m = parse_muscle_groups(item.muscle_groups)
        diff = muscle_diff([], cand_m)
        candidates.append(
            ReplaceCandidate(
                archive=item,
                source_muscles=[],
                cand_muscles=cand_m,
                shared=diff.shared,
                missing=diff.missing,
                extra=diff.extra,
                primary_match=False,
                shared_count=0,
                jaccard=0.0,
                has_muscles=bool(cand_m),
                is_mine=item.owner_user_id == user.id,
            )
        )
    candidates.sort(key=lambda c: c.score_key)
    return candidates


async def _open_draft_pool(callback: CallbackQuery, pid: int, ti: int, page: int) -> None:
    if callback.message is None or callback.from_user is None:
        return
    async with SessionLocal() as session:
        from app.services.crew import fix_active_crew

        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        await fix_active_crew(session, user)
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нет черновика", show_alert=True)
            return
        draft = parse_draft(row.draft_json)
        if not (0 <= ti < len(draft["templates"])):
            await callback.answer("Нет шаблона", show_alert=True)
            return
        candidates = await _draft_pool(session, user, draft, ti)
        title_name = draft["templates"][ti].get("name") or "шаблон"
    title = (
        f"📚 {ui.b('Мои и архив')}\n"
        f"<i>в черновик «{ui.esc(title_name)}» · живая программа не меняется</i>"
    )
    await safe_edit_text(
        callback.message,
        title,
        reply_markup=_pool_list_kb(pid, ti, candidates, page),
    )
    await callback.answer()


@priv.callback_query(F.data.regexp(r"^prop:ne:\d+:\d+$"))
async def prop_new_ex(callback: CallbackQuery, state: FSMContext) -> None:
    """Same pool as a workout add: mine/archive, create your own, photo."""
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    parts = callback.data.split(":")
    pid, ti = int(parts[-2]), int(parts[-1])
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нет черновика", show_alert=True)
            return
    await state.clear()
    await state.update_data(proposal_id=pid, ti=ti, mode="add")
    await _remember(state, callback.message)
    await safe_edit_text(callback.message, _add_pool_text(), reply_markup=_add_pool_kb(pid, ti))
    await callback.answer()


@priv.callback_query(F.data.regexp(r"^prop:own:\d+:\d+$"))
async def prop_own_ex(callback: CallbackQuery, state: FSMContext) -> None:
    """Create-your-own starts only after this tap."""
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    parts = callback.data.split(":")
    pid, ti = int(parts[-2]), int(parts[-1])
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нет черновика", show_alert=True)
            return
    await state.set_state(ProposalSG.exercise_name)
    await state.update_data(proposal_id=pid, ti=ti, mode="new")
    await _remember(state, callback.message)
    await callback.message.answer("Название своего упражнения:")
    await callback.answer()


@priv.callback_query(F.data.regexp(r"^prop:pool:\d+:\d+$"))
async def prop_pool(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None:
        return
    parts = callback.data.split(":")
    pid, ti = int(parts[-2]), int(parts[-1])
    await state.clear()
    await _open_draft_pool(callback, pid, ti, page=0)


@priv.callback_query(F.data.regexp(r"^prop:pp:\d+:\d+:\d+$"))
async def prop_pool_page(callback: CallbackQuery) -> None:
    if callback.data is None:
        return
    parts = callback.data.split(":")
    pid, ti, page = int(parts[-3]), int(parts[-2]), int(parts[-1])
    await _open_draft_pool(callback, pid, ti, page=page)


@priv.callback_query(F.data.regexp(r"^prop:pk:\d+:\d+:\d+$"))
async def prop_pick_archive(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    parts = callback.data.split(":")
    pid, ti, arch_id = int(parts[-3]), int(parts[-2]), int(parts[-1])
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нет черновика", show_alert=True)
            return
        item = await session.get(ExerciseArchive, arch_id)
        if item is None:
            await callback.answer("Нет в архиве", show_alert=True)
            return
        draft = parse_draft(row.draft_json)
        msg = add_exercise(
            draft,
            ti,
            item.name,
            int(item.target_sets or 3),
            int(item.target_reps_min or 8),
            int(item.target_reps_max or 12),
            float(item.weight_step or 2.5),
            machine_name=getattr(item, "machine_name", None),
            muscle_groups=getattr(item, "muscle_groups", None),
            superset_pair_key=getattr(item, "superset_pair_key", None),
            bodyweight=bool(getattr(item, "bodyweight", False)),
        )
        if msg:
            await callback.answer(msg, show_alert=True)
            return
        row.draft_json = dump_draft(draft)
        await session.commit()
        text = render_template(draft, ti)
        added = item.name
        names = [str(ex.get("name") or "упр.") for ex in draft["templates"][ti].get("exercises") or []]
    await state.clear()
    await safe_edit_text(callback.message, text, reply_markup=proposal_template_kb(pid, ti, names))
    await callback.answer(f"В черновик: {added}")


@priv.callback_query(F.data.regexp(r"^prop:ph:\d+:\d+$"))
async def prop_photo_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    parts = callback.data.split(":")
    pid, ti = int(parts[-2]), int(parts[-1])
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нет черновика", show_alert=True)
            return
    await state.set_state(ProposalSG.photo_wait)
    await state.update_data(proposal_id=pid, ti=ti, mode="photo")
    await _remember(state, callback.message)
    await safe_edit_text(
        callback.message,
        "Пришли фото тренажёра.\nРаспознанное попадёт в черновик, не в живую программу.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=ui.BTN_BACK, callback_data=f"prop:ne:{pid}:{ti}")]]
        ),
    )
    await callback.answer()


@priv.message(ProposalSG.photo_wait, F.photo)
async def prop_photo_receive(message: Message, state: FSMContext) -> None:
    from io import BytesIO

    from app.services.machine_card import recognize_machine_photo

    if message.from_user is None or not message.photo:
        return
    data = await state.get_data()
    pid = data.get("proposal_id")
    ti = data.get("ti")
    if pid is None or ti is None:
        await message.answer("Черновик потерялся. Открой шаблон снова.")
        await state.clear()
        return
    buf = BytesIO()
    await message.bot.download(message.photo[-1], destination=buf)
    image_bytes = buf.getvalue()
    if not image_bytes:
        await message.answer("Не удалось скачать фото. Пришли ещё раз.")
        return
    async with SessionLocal() as session:
        from app.services.archive import list_archive_visible
        from app.services.crew import fix_active_crew

        user = await get_or_create_user(
            session, message.from_user.id, message.from_user.full_name or "Athlete"
        )
        await fix_active_crew(session, user)
        visible = await list_archive_visible(
            session,
            viewer_user_id=user.id,
            crew_id=user.active_crew_id,
            prefer_personal=True,
        )
        known = [{"name": a.name, "machine_name": a.machine_name} for a in visible[:40]]
        uid, ulabel = user.id, user.display_name
    wait = await message.answer("Смотрю фото…")
    draft_card, err = await recognize_machine_photo(
        image_bytes=image_bytes,
        image_mime="image/jpeg",
        user_id=uid,
        user_label=ulabel,
        known_cards=known,
    )
    try:
        await wait.delete()
    except Exception:
        pass
    if err or not draft_card:
        await message.answer((err or "Не разобрал фото.") + " Пришли другое или вернись назад.")
        return
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, message.from_user.id, message.from_user.full_name or "Athlete"
        )
        row, aerr = await _author_draft(session, int(pid), user.id)
        if aerr or row is None:
            await message.answer(aerr or "Нет черновика")
            await state.clear()
            return
        draft = parse_draft(row.draft_json)
        msg = add_exercise(
            draft,
            int(ti),
            draft_card.name,
            int(draft_card.target_sets or 3),
            int(draft_card.target_reps_min or 8),
            int(draft_card.target_reps_max or 12),
            float(draft_card.weight_step or 2.5),
            machine_name=draft_card.machine_name,
            muscle_groups=draft_card.muscle_groups_json(),
            bodyweight=bool(draft_card.bodyweight),
        )
        if msg:
            await message.answer(msg)
            return
        row.draft_json = dump_draft(draft)
        await session.commit()
        text = render_template(draft, int(ti))
        added = draft_card.name
        names = [str(ex.get("name") or "упр.") for ex in draft["templates"][int(ti)].get("exercises") or []]
    await _edit_stored(
        message.bot, state, text, proposal_template_kb(int(pid), int(ti), names)
    )
    await state.clear()
    await message.answer(f"В черновик: {added}. Живая программа не менялась.")


@priv.message(ProposalSG.photo_wait)
async def prop_photo_need(message: Message) -> None:
    await message.answer("Нужно именно фото тренажёра. Или «Назад» в сообщении выше.")




@priv.callback_query(F.data.regexp(r"^prop:re:\d+:\d+:\d+$"))
async def prop_rename_ex(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    parts = callback.data.split(":")
    pid_s = parts[-3]
    ti_s = parts[-2]
    ei_s = parts[-1]
    pid, ti, ei = int(pid_s), int(ti_s), int(ei_s)
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нет черновика", show_alert=True)
            return
    await state.set_state(ProposalSG.exercise_name)
    await state.update_data(proposal_id=pid, ti=ti, ei=ei, mode="rename")
    await _remember(state, callback.message)
    await callback.message.answer("Новое название упражнения:")
    await callback.answer()


@priv.message(ProposalSG.exercise_name)
async def prop_ex_name_msg(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.from_user is None:
        return
    name = (message.text or "").strip()
    if len(name) < 2:
        await message.answer("Слишком короткое название.")
        return
    data = await state.get_data()
    if data.get("mode") == "rename":
        pid = int(data.get("proposal_id") or 0)
        ti = int(data.get("ti") or 0)
        ei = int(data.get("ei") or 0)
        async with SessionLocal() as session:
            user = await get_or_create_user(
                session, message.from_user.id, message.from_user.full_name or "Athlete"
            )
            row, err = await _author_draft(session, pid, user.id)
            if err or row is None:
                await state.clear()
                await message.answer(err or "Черновик закрыт.")
                return
            draft = parse_draft(row.draft_json)
            fail = rename_exercise(draft, ti, ei, name)
            if fail:
                await message.answer(fail)
                return
            row.draft_json = dump_draft(draft)
            touch(row)
            await session.commit()
            text = render_exercise(draft, ti, ei)
        chat_id = data.get("chat_id")
        message_id = data.get("message_id")
        await state.clear()
        await _edit_ids(bot, chat_id, message_id, text, proposal_exercise_kb(pid, ti, ei))
        await message.answer("Название в черновике обновлено.")
        return
    await state.set_state(ProposalSG.exercise_targets)
    await state.update_data(ex_name=name[:128], default_step=2.5)
    await message.answer("Цели: сеты, повтор от, повтор до, шаг. Пример: <b>3 8 12</b> или <b>4 6 8 2.5</b>")


@priv.callback_query(F.data.regexp(r"^prop:se:\d+:\d+:\d+$"))
async def prop_sets(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    parts = callback.data.split(":")
    pid_s = parts[-3]
    ti_s = parts[-2]
    ei_s = parts[-1]
    pid, ti, ei = int(pid_s), int(ti_s), int(ei_s)
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нет черновика", show_alert=True)
            return
        draft = parse_draft(row.draft_json)
        try:
            step = float(draft["templates"][ti]["exercises"][ei].get("weight_step") or 2.5)
        except (IndexError, KeyError, TypeError):
            await callback.answer("Нет такого упражнения", show_alert=True)
            return
    await state.set_state(ProposalSG.exercise_targets)
    await state.update_data(
        proposal_id=pid, ti=ti, ei=ei, mode="edit", ex_name=None, default_step=step
    )
    await _remember(state, callback.message)
    await callback.message.answer("Новые цели: сеты, мин, макс, шаг. Пример: <b>4 8 12 2.5</b>")
    await callback.answer()


@priv.message(ProposalSG.exercise_targets)
async def prop_targets_msg(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.from_user is None:
        return
    data = await state.get_data()
    parsed = parse_targets(message.text or "", default_step=data.get("default_step"))
    if not parsed:
        await message.answer("Формат: 3 8 12 или 4 6 8 2.5")
        return
    sets, rmin, rmax, step = parsed
    pid = int(data.get("proposal_id") or 0)
    ti = int(data.get("ti") or 0)
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, message.from_user.id, message.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await state.clear()
            await message.answer(err or "Черновик закрыт.")
            return
        draft = parse_draft(row.draft_json)
        if data.get("mode") == "edit":
            ei = int(data.get("ei") or 0)
            fail = set_targets(draft, ti, ei, sets, rmin, rmax, step)
        else:
            fail = add_exercise(draft, ti, str(data.get("ex_name") or ""), sets, rmin, rmax, step)
            ei = len((draft["templates"][ti].get("exercises") or [])) - 1 if not fail else 0
        if fail:
            await message.answer(fail)
            return
        row.draft_json = dump_draft(draft)
        touch(row)
        await session.commit()
        names = [str(ex.get("name") or "упр.") for ex in draft["templates"][ti].get("exercises") or []]
        text = render_template(draft, ti)
    chat_id = data.get("chat_id")
    message_id = data.get("message_id")
    await state.clear()
    await _edit_ids(bot, chat_id, message_id, text, proposal_template_kb(pid, ti, names))
    await message.answer("Черновик обновлён.")


@priv.callback_query(F.data.regexp(r"^prop:de:\d+:\d+:\d+$"))
async def prop_del_ex_ask(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    await state.clear()
    parts = callback.data.split(":")
    pid_s = parts[-3]
    ti_s = parts[-2]
    ei_s = parts[-1]
    pid, ti, ei = int(pid_s), int(ti_s), int(ei_s)
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нет черновика", show_alert=True)
            return
        draft = parse_draft(row.draft_json)
        try:
            name = draft["templates"][ti]["exercises"][ei].get("name") or "упражнение"
        except (IndexError, KeyError):
            await callback.answer("Нет такого упражнения", show_alert=True)
            return
    await safe_edit_text(
        callback.message,
        f"Убрать «{ui.esc(name)}» из черновика?",
        reply_markup=proposal_delete_kb(f"prop:dey:{pid}:{ti}:{ei}", f"prop:e:{pid}:{ti}:{ei}"),
    )
    await callback.answer()


@priv.callback_query(F.data.regexp(r"^prop:dey:\d+:\d+:\d+$"))
async def prop_del_ex_yes(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    await state.clear()
    parts = callback.data.split(":")
    pid_s = parts[-3]
    ti_s = parts[-2]
    ei_s = parts[-1]
    pid, ti, ei = int(pid_s), int(ti_s), int(ei_s)
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нет черновика", show_alert=True)
            return
        draft = parse_draft(row.draft_json)
        fail = delete_exercise(draft, ti, ei)
        if fail:
            await callback.answer(fail, show_alert=True)
            return
        row.draft_json = dump_draft(draft)
        touch(row)
        await session.commit()
        names = [str(ex.get("name") or "упр.") for ex in draft["templates"][ti].get("exercises") or []]
        text = render_template(draft, ti)
    await safe_edit_text(callback.message, text, reply_markup=proposal_template_kb(pid, ti, names))
    await callback.answer("Убрано")


@priv.callback_query(F.data.regexp(r"^prop:sc:\d+$"))
async def prop_schedule(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    await state.clear()
    pid = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нет черновика", show_alert=True)
            return
        draft = parse_draft(row.draft_json)
        labels = []
        for i in range(7):
            key = draft["schedule"].get(str(i))
            labels.append(f"{WEEKDAY_SHORT[i]} · {template_name(draft, key)}")
        text = render_schedule(draft)
    await safe_edit_text(callback.message, text, reply_markup=proposal_schedule_kb(pid, labels))
    await callback.answer()


@priv.callback_query(F.data.regexp(r"^prop:sd:\d+:\d+$"))
async def prop_day(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    await state.clear()
    parts = callback.data.split(":")
    pid_s = parts[-2]
    wd_s = parts[-1]
    pid, wd = int(pid_s), int(wd_s)
    if not 0 <= wd <= 6:
        await callback.answer("Нет такого дня", show_alert=True)
        return
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нет черновика", show_alert=True)
            return
        draft = parse_draft(row.draft_json)
        names = [str(t.get("name") or "шаблон") for t in draft["templates"]]
    if not names:
        await callback.answer("Сначала добавь шаблон", show_alert=True)
        return
    await safe_edit_text(
        callback.message,
        f"Шаблон на {WEEKDAY_FULL[wd]}:",
        reply_markup=proposal_day_kb(pid, wd, names),
    )
    await callback.answer()


@priv.callback_query(F.data.regexp(r"^prop:ss:\d+:\d+:-?\d+$"))
async def prop_set_day(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    await state.clear()
    parts = callback.data.split(":")
    pid_s = parts[-3]
    wd_s = parts[-2]
    ti_s = parts[-1]
    pid, wd, ti = int(pid_s), int(wd_s), int(ti_s)
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нет черновика", show_alert=True)
            return
        draft = parse_draft(row.draft_json)
        fail = set_day(draft, wd, None if ti < 0 else ti)
        if fail:
            await callback.answer(fail, show_alert=True)
            return
        row.draft_json = dump_draft(draft)
        touch(row)
        await session.commit()
        labels = []
        for i in range(7):
            key = draft["schedule"].get(str(i))
            labels.append(f"{WEEKDAY_SHORT[i]} · {template_name(draft, key)}")
        text = render_schedule(draft)
    await safe_edit_text(callback.message, text, reply_markup=proposal_schedule_kb(pid, labels))
    await callback.answer("График в черновике")


async def _store_preview(session, proposal: ProgramProposal, blurb: str, diff: dict) -> str:
    voters = []
    # Preview roster is the current members, same people who will be snapshotted on send
    # if nobody joins or leaves in between. Re-snapshotted again at send.
    members = await crew_member_rows(session, proposal.crew_id)
    for member in members:
        if member.user is None:
            continue
        voters.append({"id": member.user.id, "name": member.user.display_name})
    proposal.blurb = blurb
    proposal.diff_json = json.dumps(diff, ensure_ascii=False)
    touch(proposal)
    return render_post(blurb, voters, {})


@priv.callback_query(F.data.regexp(r"^prop:go:\d+$"))
async def prop_to_preview(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    await state.clear()
    pid = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нет черновика", show_alert=True)
            return
        draft = parse_draft(row.draft_json)
        live = await snapshot_live(session, row.crew_id)
        diff = compute_diff(live, draft)
        if diff_is_empty(diff):
            await callback.answer("Нет отличий от текущей программы", show_alert=True)
            return
        await callback.answer()
        crew_name = await _crew_name(session, row.crew_id)
        from app.services.program_changelog import list_program_changes

        changes = await list_program_changes(session, limit=10, crew_id=row.crew_id)
        author_id = user.id
        author_label = user.display_name
    await safe_edit_text(callback.message, "Собираю текст для тусовки…")
    blurb = await compose_blurb(
        crew_name=crew_name,
        diff=diff,
        change_log=changes,
        user_id=author_id,
        user_label=author_label,
    )
    async with SessionLocal() as session:
        row = await session.get(ProgramProposal, pid)
        if row is None or row.status != "draft":
            return
        text = await _store_preview(session, row, blurb, diff)
        await session.commit()
    await safe_edit_text(callback.message, text, reply_markup=proposal_preview_kb(pid))


@priv.callback_query(F.data.regexp(r"^prop:ai:\d+$"))
async def prop_reask(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    await state.clear()
    pid = int(callback.data.split(":")[-1])
    await callback.answer()
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нет черновика", show_alert=True)
            return
        draft = parse_draft(row.draft_json)
        live = await snapshot_live(session, row.crew_id)
        diff = compute_diff(live, draft)
        crew_name = await _crew_name(session, row.crew_id)
        from app.services.program_changelog import list_program_changes

        changes = await list_program_changes(session, limit=10, crew_id=row.crew_id)
        author_id = user.id
        author_label = user.display_name
        if diff_is_empty(diff):
            blurb = fallback_blurb(crew_name, diff)
            text = await _store_preview(session, row, blurb, diff)
            await session.commit()
            await safe_edit_text(callback.message, text, reply_markup=proposal_preview_kb(pid))
            return
    await safe_edit_text(callback.message, "Спрашиваю ИИ ещё раз…")
    blurb = await compose_blurb(
        crew_name=crew_name,
        diff=diff,
        change_log=changes,
        user_id=author_id,
        user_label=author_label,
    )
    async with SessionLocal() as session:
        row = await session.get(ProgramProposal, pid)
        if row is None or row.status != "draft" or row.author_user_id != author_id:
            return
        text = await _store_preview(session, row, blurb, diff)
        await session.commit()
    await safe_edit_text(callback.message, text, reply_markup=proposal_preview_kb(pid))


@priv.callback_query(F.data.regexp(r"^prop:rw:\d+$"))
async def prop_rewrite(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    pid = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нет черновика", show_alert=True)
            return
    await state.set_state(ProposalSG.blurb)
    await state.update_data(proposal_id=pid)
    await _remember(state, callback.message)
    await callback.message.answer("Пришли текст, который увидит тусовка. Без кнопок — их добавит бот.")
    await callback.answer()


@priv.message(ProposalSG.blurb)
async def prop_blurb_msg(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.from_user is None:
        return
    text_in = (message.text or "").strip()
    if len(text_in) < 2:
        await message.answer("Слишком короткий текст.")
        return
    if len(text_in) > 1500:
        text_in = text_in[:1499].rstrip() + "…"
    data = await state.get_data()
    pid = int(data.get("proposal_id") or 0)
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, message.from_user.id, message.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await state.clear()
            await message.answer(err or "Черновик закрыт.")
            return
        shown = await _store_preview(session, row, text_in, json.loads(row.diff_json or "{}"))
        await session.commit()
    chat_id = data.get("chat_id")
    message_id = data.get("message_id")
    await state.clear()
    await _edit_ids(bot, chat_id, message_id, shown, proposal_preview_kb(pid))
    await message.answer("Текст для тусовки обновлён. В чат ещё ничего не ушло.")


@priv.callback_query(F.data.regexp(r"^prop:bd:\d+$"))
async def prop_back_draft(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    await state.clear()
    pid = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нет черновика", show_alert=True)
            return
        text, kb, _d, _diff = await _home_view(session, row)
    await safe_edit_text(callback.message, text, reply_markup=kb)
    await callback.answer()


@priv.callback_query(F.data.regexp(r"^prop:ok:\d+$"))
async def prop_send(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    await state.clear()
    pid = int(callback.data.split(":")[-1])
    if pid in _send_lock:
        await callback.answer("Уже отправляю", show_alert=True)
        return
    _send_lock.add(pid)
    try:
        await callback.answer()
        async with SessionLocal() as session:
            user = await get_or_create_user(
                session, callback.from_user.id, callback.from_user.full_name or "Athlete"
            )
            row, err = await _author_draft(session, pid, user.id)
            if err or row is None:
                await callback.answer(err or "Нельзя отправить", show_alert=True)
                return
            blurb = (row.blurb or "").strip()
            if not blurb:
                await callback.answer("Сначала собери текст", show_alert=True)
                return
            draft = parse_draft(row.draft_json)
            live = await snapshot_live(session, row.crew_id)
            diff = compute_diff(live, draft)
            if diff_is_empty(diff):
                await callback.answer("Черновик совпал с живой программой", show_alert=True)
                return
            chat = await active_group_for_crew(session, row.crew_id)
            if chat is None:
                await callback.answer("Нет активного чата тусовки", show_alert=True)
                return
            members = await crew_member_rows(session, row.crew_id)
            voters = [
                {"id": m.user.id, "name": m.user.display_name}
                for m in members
                if m.user is not None
            ]
            if not voters:
                await callback.answer("В тусовке некому голосовать", show_alert=True)
                return
            chat_id = chat.chat_id
            row.diff_json = json.dumps(diff, ensure_ascii=False)
            post = render_post(blurb, voters, {})
        try:
            sent = await bot.send_message(chat_id, post, reply_markup=proposal_vote_kb(pid))
        except Exception as exc:
            logger.warning("proposal group send failed: %s", type(exc).__name__)
            await callback.message.answer("Не смог написать в чат тусовки. Черновик на месте.")
            return
        async with SessionLocal() as session:
            row = await session.get(ProgramProposal, pid)
            if row is None or row.status != "draft":
                try:
                    await bot.delete_message(chat_id, sent.message_id)
                except Exception:
                    pass
                return
            row.status = "voting"
            row.group_chat_id = chat_id
            row.group_message_id = sent.message_id
            row.voter_ids_json = json.dumps(voters, ensure_ascii=False)
            row.blurb = blurb
            touch(row)
            await session.commit()
        await safe_edit_text(
            callback.message,
            "Отправлено в тусовку. Ждём, пока все нажмут «Да» или «Нет».",
            reply_markup=program_advice_kb(),
        )
    finally:
        _send_lock.discard(pid)


def _vote_map(rows: list[ProgramProposalVote]) -> dict[int, str]:
    return {int(row.user_id): row.vote for row in rows}


async def _refresh_vote_message(bot: Bot, proposal: ProgramProposal, votes: dict[int, str], footer: str | None) -> None:
    if proposal.group_chat_id is None or proposal.group_message_id is None:
        return
    voters = _voters(proposal.voter_ids_json)
    text = render_post(proposal.blurb or "", voters, votes, footer)
    markup = (
        InlineKeyboardMarkup(inline_keyboard=[])
        if footer
        else proposal_vote_kb(proposal.id)
    )
    try:
        await bot.edit_message_text(
            text,
            chat_id=proposal.group_chat_id,
            message_id=proposal.group_message_id,
            reply_markup=markup,
        )
    except TelegramBadRequest as exc:
        if not is_benign_telegram_error(exc):
            logger.warning("vote message edit failed: %s", exc)


@grp.callback_query(F.data.regexp(r"^prop:v:\d+:[yn]$"))
async def prop_vote(callback: CallbackQuery, bot: Bot) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    parts = callback.data.split(":")
    pid_s = parts[-2]
    yn = parts[-1]
    pid = int(pid_s)
    choice = "yes" if yn == "y" else "no"
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        proposal = await session.get(ProgramProposal, pid)
        if proposal is None or proposal.status != "voting":
            await callback.answer("Голосование уже закрыто", show_alert=True)
            return
        if callback.message.chat.id != proposal.group_chat_id or callback.message.message_id != proposal.group_message_id:
            await callback.answer("Это не актуальное голосование", show_alert=True)
            return
        voters = _voters(proposal.voter_ids_json)
        allowed = {v["id"] for v in voters}
        if user.id not in allowed:
            await callback.answer(
                "Голосовать могут только те, кто был в тусовке на момент отправки.",
                show_alert=True,
            )
            return
        existing = (
            await session.execute(
                select(ProgramProposalVote).where(
                    ProgramProposalVote.proposal_id == pid,
                    ProgramProposalVote.user_id == user.id,
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            session.add(ProgramProposalVote(proposal_id=pid, user_id=user.id, vote=choice))
        else:
            existing.vote = choice
        await session.commit()
        vote_rows = (
            await session.execute(
                select(ProgramProposalVote).where(ProgramProposalVote.proposal_id == pid)
            )
        ).scalars().all()
        votes = _vote_map(list(vote_rows))
        complete = bool(voters) and all(v["id"] in votes for v in voters)
    await callback.answer("Голос учтён")
    if not complete:
        async with SessionLocal() as session:
            proposal = await session.get(ProgramProposal, pid)
            if proposal and proposal.status == "voting":
                await _refresh_vote_message(bot, proposal, votes, None)
        return

    footer = None
    final_votes = votes
    async with SessionLocal() as session:
        async with session.begin():
            from sqlalchemy import text

            await session.execute(
                text(
                    "UPDATE program_proposals SET status='closing' "
                    "WHERE id=:id AND status='voting'"
                ),
                {"id": pid},
            )
            proposal = (
                await session.execute(
                    select(ProgramProposal)
                    .where(ProgramProposal.id == pid)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one()
            if proposal.status != "closing":
                final_status = proposal.status
            else:
                vote_rows = (
                    await session.execute(
                        select(ProgramProposalVote).where(ProgramProposalVote.proposal_id == pid)
                    )
                ).scalars().all()
                final_votes = _vote_map(list(vote_rows))
                voters = _voters(proposal.voter_ids_json)
                complete_now = bool(voters) and all(v["id"] in final_votes for v in voters)
                if not complete_now:
                    proposal.status = "voting"
                    final_status = "voting"
                elif all(final_votes.get(v["id"]) == "yes" for v in voters):
                    await apply_draft(session, proposal, proposal.author_user_id)
                    proposal.status = "accepted"
                    proposal.closed_at = datetime.now(timezone.utc)
                    touch(proposal)
                    final_status = "accepted"
                    footer = ui.b("Программу обновили — все за.")
                else:
                    proposal.status = "rejected"
                    proposal.closed_at = datetime.now(timezone.utc)
                    touch(proposal)
                    final_status = "rejected"
                    footer = ui.b("Не приняли: есть «Нет». Живая программа без изменений.")
            if final_status == "voting":
                footer = None
            elif final_status == "accepted" and footer is None:
                footer = ui.b("Программу обновили — все за.")
            elif final_status == "rejected" and footer is None:
                footer = ui.b("Не приняли: есть «Нет». Живая программа без изменений.")
            elif final_status not in {"accepted", "rejected", "voting"}:
                footer = None
        proposal_fresh = await session.get(ProgramProposal, pid)
    if proposal_fresh is None:
        return
    if proposal_fresh.status == "voting":
        await _refresh_vote_message(bot, proposal_fresh, final_votes, None)
        return
    if proposal_fresh.status in {"accepted", "rejected"}:
        vote_rows = []
        async with SessionLocal() as session:
            vote_rows = list(
                (
                    await session.execute(
                        select(ProgramProposalVote).where(ProgramProposalVote.proposal_id == pid)
                    )
                ).scalars().all()
            )
            proposal_fresh = await session.get(ProgramProposal, pid)
        if proposal_fresh is None:
            return
        show_footer = footer
        if proposal_fresh.status == "accepted":
            show_footer = ui.b("Программу обновили — все за.")
        elif proposal_fresh.status == "rejected":
            show_footer = ui.b("Не приняли: есть «Нет». Живая программа без изменений.")
        await _refresh_vote_message(bot, proposal_fresh, _vote_map(vote_rows), show_footer)


def _counts(status: str, voters: list[dict], votes: dict[int, str]) -> tuple[int, int, int]:
    if status not in {"voting", "accepted", "rejected", "closing"}:
        return 0, 0, 0
    yes = sum(1 for v in voters if votes.get(v["id"]) == "yes")
    no = sum(1 for v in voters if votes.get(v["id"]) == "no")
    pending = sum(1 for v in voters if v["id"] not in votes)
    return yes, no, pending


@priv.callback_query(F.data.regexp(r"^adm:proposals(?::\d+)?$"))
async def adm_proposals(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Admin"
        )
        if not can_open_admin(user):
            await callback.answer("Нет доступа", show_alert=True)
            return
        parts = callback.data.split(":")
        offset = int(parts[2]) if len(parts) > 2 else 0
        page = 8
        rows = (
            await session.execute(
                select(ProgramProposal)
                .options(
                    selectinload(ProgramProposal.crew),
                    selectinload(ProgramProposal.author),
                    selectinload(ProgramProposal.votes),
                )
                .order_by(ProgramProposal.id.desc())
                .offset(offset)
                .limit(page + 1)
            )
        ).scalars().all()
    has_next = len(rows) > page
    rows = rows[:page]
    lines = [f"{ui.b(ui.BTN_ADM_PROPOSALS)}", "<i>Время — МСК.</i>", ""]
    buttons: list[tuple[int, str]] = []
    if not rows:
        lines.append("Пока пусто.")
    for row in rows:
        crew = row.crew.name if row.crew else "тусовка"
        author = row.author.display_name if row.author else "—"
        when = ui.format_user_datetime(row.created_at)
        voters = _voters(row.voter_ids_json)
        votes = {v.user_id: v.vote for v in (row.votes or [])}
        yes, no, pending = _counts(row.status, voters, votes)
        status = STATUS_RU.get(row.status, row.status)
        lines.append(
            f"#{row.id} · {ui.esc(status)} · {ui.esc(crew)}\n"
            f"{ui.esc(author)} · {ui.esc(when)}\n"
            f"да {yes} / нет {no} / ждут {pending}"
        )
        lines.append("")
        buttons.append((row.id, f"#{row.id} {status}"))
    await safe_edit_text(
        callback.message,
        _clip("\n".join(lines).rstrip()),
        reply_markup=admin_proposals_kb(buttons, offset=offset, has_next=has_next),
    )
    await callback.answer()


@priv.callback_query(F.data.regexp(r"^adm:prop:\d+$"))
async def adm_proposal_one(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    pid = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Admin"
        )
        if not can_open_admin(user):
            await callback.answer("Нет доступа", show_alert=True)
            return
        row = (
            await session.execute(
                select(ProgramProposal)
                .where(ProgramProposal.id == pid)
                .options(
                    selectinload(ProgramProposal.crew),
                    selectinload(ProgramProposal.author),
                    selectinload(ProgramProposal.votes).selectinload(ProgramProposalVote.user),
                )
            )
        ).scalar_one_or_none()
        if row is None:
            await callback.answer("Нет такого предложения", show_alert=True)
            return
        try:
            diff = json.loads(row.diff_json or "{}")
        except json.JSONDecodeError:
            diff = {}
        if not diff.get("lines") and row.status == "draft":
            live = await snapshot_live(session, row.crew_id)
            diff = compute_diff(live, parse_draft(row.draft_json))
        voters = _voters(row.voter_ids_json)
        names = {v["id"]: v["name"] for v in voters}
        votes = {}
        vote_lines = []
        for vote in row.votes or []:
            votes[vote.user_id] = vote.vote
            person = vote.user.display_name if vote.user else names.get(vote.user_id, str(vote.user_id))
            mark = "Да" if vote.vote == "yes" else "Нет"
            vote_lines.append(f"· {mark} — {ui.esc(person)}")
        voted_ids = set(votes)
        for voter in voters:
            if voter["id"] not in voted_ids:
                vote_lines.append(f"· ждёт — {ui.esc(voter['name'])}")
        yes, no, pending = _counts(row.status, voters, votes)
        crew = row.crew.name if row.crew else "тусовка"
        author = row.author.display_name if row.author else "—"
        when = ui.format_user_datetime(row.created_at)
        blurb = (row.blurb or "").strip() or "Текст для тусовки ещё не собран."
        text = _clip(
            "\n".join(
                [
                    f"{ui.b(f'Предложение #{row.id}')} · {ui.esc(STATUS_RU.get(row.status, row.status))}",
                    f"Тусовка: {ui.esc(crew)}",
                    f"Автор: {ui.esc(author)}",
                    f"Создано: {ui.esc(when)} МСК",
                    f"Да {yes} · Нет {no} · Ждут {pending}",
                    "",
                    ui.b("Текст в чат"),
                    ui.coach_html(blurb),
                    "",
                    ui.b("Что меняется"),
                    diff_summary_html(diff),
                    "",
                    ui.b("Голоса"),
                    "\n".join(vote_lines) if vote_lines else "Пока никто не голосовал.",
                ]
            )
        )
    await safe_edit_text(callback.message, text, reply_markup=admin_proposal_detail_kb())
    await callback.answer()
