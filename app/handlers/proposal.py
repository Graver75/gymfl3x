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
    admin_proposal_force_confirm_kb,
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
    force_close_proposal,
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
    yes, stale_yes, no, waiting = [], [], [], []
    for voter in voters:
        name = ui.esc(voter["name"])
        choice = votes.get(int(voter["id"]))
        if choice == "yes":
            yes.append(name)
        elif choice == "yes_stale":
            stale_yes.append(name)
        elif choice == "no":
            no.append(name)
        else:
            waiting.append(name)

    def fmt(items: list[str]) -> str:
        return ", ".join(items) if items else "—"

    lines = [
        f"<b>Голоса</b>",
        f"✅ Да — {fmt(yes)}",
    ]
    if stale_yes:
        lines.append(f"🔁 Да (прошлая версия) — {fmt(stale_yes)}")
    lines.extend(
        [
            f"❌ Нет — {fmt(no)}",
            f"⏳ Ждут — {fmt(waiting)}",
        ]
    )
    return "\n".join(lines)


def _vote_is_cast(choice: str | None) -> bool:
    """Confirmed yes/no count; yes_stale still needs reconfirm."""
    return choice in {"yes", "no"}


def _votes_unanimous_yes(voters: list[dict], votes: dict[int, str]) -> bool:
    return bool(voters) and all(votes.get(int(v["id"])) == "yes" for v in voters)


def _votes_all_cast(voters: list[dict], votes: dict[int, str]) -> bool:
    return bool(voters) and all(_vote_is_cast(votes.get(int(v["id"]))) for v in voters)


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
    from app.services.rotation import MODE_ROTATION, normalize_mode

    if normalize_mode(draft.get("schedule_mode")) == MODE_ROTATION:
        lines.append("")
        lines.append(ui.b("Ротация"))
        order = " → ".join(ui.esc(t.get("name") or "?") for t in templates) or "—"
        lines.append(order)
        lines.append(
            "<i>У каждого свой следующий день. "
            "Дни недели ниже — напоминания, если заданы, и график на случай возврата.</i>"
        )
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
        "Найди через поиск, возьми из «Мои»/архива, сфоткай или заведи новое.\n"
        "<i>В черновик шаблона · живая программа не меняется.</i>"
    )


def _add_pool_kb(pid: int, ti: int) -> InlineKeyboardMarkup:
    from app.ui_buttons import btn, cta, ok

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [btn(ui.BTN_EX_SEARCH, "xs:start")],
            [btn(ui.BTN_POOL_MINE, f"prop:pool:{pid}:{ti}:m")],
            [btn(ui.BTN_POOL_ARCHIVE, f"prop:pool:{pid}:{ti}:a")],
            [ok(ui.BTN_REPLACE_NEW, f"prop:own:{pid}:{ti}")],
            [cta(ui.BTN_REPLACE_PHOTO, f"prop:ph:{pid}:{ti}")],
            [btn(ui.BTN_BACK, f"prop:t:{pid}:{ti}")],
        ]
    )


def _pool_scope(raw: str | None) -> str:
    key = (raw or "archive").strip().lower()
    if key in {"m", "mine", "my", "moi"}:
        return "mine"
    return "archive"


def _pool_list_kb(
    pid: int, ti: int, candidates: list, page: int, *, scope: str = "archive"
) -> InlineKeyboardMarkup:
    from app.services.exercise_replace import candidate_button_label

    scope_key = "m" if scope == "mine" else "a"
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
        nav.append(
            InlineKeyboardButton(
                text=ui.ICO_PREV,
                callback_data=f"prop:pp:{pid}:{ti}:{scope_key}:{page - 1}",
            )
        )
    if pages > 1:
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="adm:noop"))
    if page + 1 < pages:
        nav.append(
            InlineKeyboardButton(
                text=ui.ICO_NEXT,
                callback_data=f"prop:pp:{pid}:{ti}:{scope_key}:{page + 1}",
            )
        )
    if nav:
        rows.append(nav)
    if not chunk:
        empty = (
            ui.BTN_EX_SEARCH_EMPTY_MINE if scope == "mine" else ui.BTN_EX_SEARCH_EMPTY_ARCH
        )
        rows.append([InlineKeyboardButton(text=empty, callback_data="adm:noop")])
    rows.append([InlineKeyboardButton(text=ui.BTN_BACK, callback_data=f"prop:ne:{pid}:{ti}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _draft_pool(session, user, draft: dict, ti: int, *, scope: str = "archive"):
    from app.data.muscle_groups import parse_muscle_groups
    from app.services.archive import list_pool, name_key
    from app.services.exercise_replace import ReplaceCandidate, muscle_diff

    exclude = {
        name_key(ex.get("name") or "")
        for ex in (draft["templates"][ti].get("exercises") or [])
    }
    items = await list_pool(
        session,
        viewer_user_id=user.id,
        crew_id=user.active_crew_id,
        scope=scope,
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


async def _open_draft_pool(
    callback: CallbackQuery, pid: int, ti: int, page: int, *, scope: str = "archive"
) -> None:
    if callback.message is None or callback.from_user is None:
        return
    scope_key = _pool_scope(scope)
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
        candidates = await _draft_pool(session, user, draft, ti, scope=scope_key)
        title_name = draft["templates"][ti].get("name") or "шаблон"
    scope_label = "Мои упражнения" if scope_key == "mine" else "Архив"
    title = (
        f"📚 {ui.b(scope_label)}\n"
        f"<i>в черновик «{ui.esc(title_name)}» · живая программа не меняется</i>"
    )
    await safe_edit_text(
        callback.message,
        title,
        reply_markup=_pool_list_kb(pid, ti, candidates, page, scope=scope_key),
    )
    await callback.answer()


async def apply_archive_to_proposal(
    callback: CallbackQuery,
    state: FSMContext,
    *,
    pid: int,
    ti: int,
    arch_id: int,
) -> bool:
    """Add archive item into proposal draft template. Returns True on success."""
    if callback.message is None or callback.from_user is None:
        return False
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, pid, user.id)
        if err or row is None:
            await callback.answer(err or "Нет черновика", show_alert=True)
            return False
        item = await session.get(ExerciseArchive, arch_id)
        if item is None:
            await callback.answer("Нет в архиве", show_alert=True)
            return False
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
            timed=bool(getattr(item, "timed", False)),
        )
        if msg:
            await callback.answer(msg, show_alert=True)
            return False
        row.draft_json = dump_draft(draft)
        await session.commit()
        text = render_template(draft, ti)
        added = item.name
        names = [
            str(ex.get("name") or "упр.")
            for ex in draft["templates"][ti].get("exercises") or []
        ]
    await state.clear()
    await safe_edit_text(callback.message, text, reply_markup=proposal_template_kb(pid, ti, names))
    await callback.answer(f"В черновик: {added}")
    return True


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


@priv.callback_query(F.data.regexp(r"^prop:pool:\d+:\d+(?::[ma])?$"))
async def prop_pool(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None:
        return
    parts = callback.data.split(":")
    # prop:pool:pid:ti or prop:pool:pid:ti:m|a
    if len(parts) >= 5 and parts[-1] in {"m", "a"}:
        scope = _pool_scope(parts[-1])
        pid, ti = int(parts[-3]), int(parts[-2])
    else:
        scope = "archive"
        pid, ti = int(parts[-2]), int(parts[-1])
    await state.update_data(proposal_id=pid, ti=ti, mode="add")
    await _open_draft_pool(callback, pid, ti, page=0, scope=scope)


@priv.callback_query(F.data.regexp(r"^prop:pp:\d+:\d+(?::[ma])?:\d+$"))
async def prop_pool_page(callback: CallbackQuery) -> None:
    if callback.data is None:
        return
    parts = callback.data.split(":")
    # prop:pp:pid:ti:page or prop:pp:pid:ti:scope:page
    if len(parts) >= 6 and parts[-2] in {"m", "a"}:
        scope = _pool_scope(parts[-2])
        pid, ti, page = int(parts[-4]), int(parts[-3]), int(parts[-1])
    else:
        scope = "archive"
        pid, ti, page = int(parts[-3]), int(parts[-2]), int(parts[-1])
    await _open_draft_pool(callback, pid, ti, page=page, scope=scope)


@priv.callback_query(F.data.regexp(r"^prop:pk:\d+:\d+:\d+$"))
async def prop_pick_archive(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    parts = callback.data.split(":")
    pid, ti, arch_id = int(parts[-3]), int(parts[-2]), int(parts[-1])
    await apply_archive_to_proposal(
        callback, state, pid=pid, ti=ti, arch_id=arch_id
    )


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
        "📷 Пришли <b>фото тренажёра</b>\nСначала карточка и совпадения. В черновик — только после подтверждения.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=ui.BTN_BACK, callback_data=f"prop:ne:{pid}:{ti}")]]
        ),
    )
    await callback.answer()


@priv.message(ProposalSG.photo_wait, F.photo)
async def prop_photo_receive(message: Message, state: FSMContext) -> None:
    """Recognize, then the same match list / machine card as a workout photo."""
    from io import BytesIO

    from app.services.machine_card import pick_ai_photo, recognize_machine_photo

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
    await message.bot.download(pick_ai_photo(message.photo), destination=buf)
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
    card, err = await recognize_machine_photo(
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
    if err or not card:
        await message.answer((err or "Не разобрал фото.") + " Пришли другое или вернись назад.")
        return
    await state.update_data(repl_draft=card.to_fsm(), repl_field=None)
    await _offer_photo_matches(message, state, edit=False, who=message)


@priv.message(ProposalSG.photo_wait)
async def prop_photo_need(message: Message) -> None:
    await message.answer("Нужно именно фото тренажёра. Или «Назад» в сообщении выше.")


def _photo_card(data: dict):
    from app.services.machine_card import MachineCardDraft

    return MachineCardDraft.from_fsm(data.get("repl_draft"))


def _photo_card_text(card, *, foot: str) -> str:
    from app.data.muscle_groups import format_muscles_ru

    if getattr(card, "timed", False):
        load = "на время"
    elif card.bodyweight:
        load = "свой вес"
    else:
        load = "внешний вес"
    muscles = format_muscles_ru(card.muscle_groups) or "—"
    machine = (card.machine_name or "").strip() or "—"
    target = (
        f"{card.target_sets}×{card.target_reps_min}-{card.target_reps_max}"
        f" · шаг {card.weight_step:g} кг"
    )
    body = (
        f"{ui.b(card.name)}\n"
        f"<code>{ui.esc(machine)}</code>\n"
        f"💪 {ui.esc(muscles)}\n"
        f"⚖️ {ui.esc(load)} · {ui.ICO_TARGET} {ui.b(target)}"
    )
    if card.confidence is not None:
        body += f"\n<i>ИИ {card.confidence:.0%}</i>"
    if not card.muscle_groups:
        body += "\n⚠ мышцы не указаны — нажми «Мышцы»"
    head = f"📷 {ui.b('Фото в черновик')}"
    return f"{head}\n\n{ui.card(body)}\n\n{foot}"


def _photo_matches_kb(matches: list, pid: int, ti: int) -> InlineKeyboardMarkup:
    from app.ui_buttons import btn, ok

    rows = [
        [btn(f"📦 Взять: {label[:40]}", f"prop:phk:{pid}:{ti}:{arch_id}")]
        for arch_id, label in matches[:5]
    ]
    rows.append([ok(ui.BTN_REPLACE_NEW, "prop:phcard")])
    rows.append([btn(ui.BTN_BACK, f"prop:t:{pid}:{ti}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _photo_draft_kb(card, *, pid: int, ti: int) -> InlineKeyboardMarkup:
    from app.ui_buttons import btn, ok

    load = "⚖️ → Свой вес" if not card.bodyweight else "⚖️ → Внешний вес"
    time_label = "⏱ На время: да" if getattr(card, "timed", False) else "⏱ На время: нет"
    back = f"prop:t:{pid}:{ti}"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [btn("✏️ Название", "prop:phf:name"), btn("🏋️ Тренажёр", "prop:phf:mach")],
            [btn("💪 Мышцы", "prop:phmus"), btn("🎯 Цель", "prop:phf:tgt")],
            [btn(load, "prop:phbw"), btn(time_label, "prop:phtime")],
            [ok("✅ В черновик", "prop:phsave")],
            [btn(ui.BTN_BACK, back)],
        ]
    )


def _matches_from_state(data: dict) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for row in data.get("repl_match_list") or []:
        try:
            out.append((int(row[0]), str(row[1])))
        except (TypeError, ValueError, IndexError):
            continue
    return out


async def _photo_match_list(who, card) -> list[tuple[int, str]]:
    from app.services.crew import fix_active_crew
    from app.services.machine_card import find_card_duplicates

    tg = who.from_user
    async with SessionLocal() as session:
        user = await get_or_create_user(session, tg.id, tg.full_name or "Athlete")
        await fix_active_crew(session, user)
        dups = await find_card_duplicates(
            session,
            name=card.name,
            machine_name=card.machine_name,
            viewer_user_id=user.id,
            crew_id=user.active_crew_id,
            muscles=card.muscle_groups,
        )
        return dups.take_existing_candidates()


async def _show_photo_matches(target, state: FSMContext, matches: list, *, edit: bool) -> None:
    data = await state.get_data()
    card = _photo_card(data)
    if card is None:
        return
    pid, ti = int(data["proposal_id"]), int(data["ti"])
    await state.set_state(ProposalSG.photo_card)
    text = _photo_card_text(card, foot="✅ <b>Найдено!</b> Вот:")
    kb = _photo_matches_kb(matches, pid, ti)
    if edit and hasattr(target, "edit_text"):
        await safe_edit_text(target, text, reply_markup=kb)
    else:
        await target.answer(text, reply_markup=kb)


async def _show_photo_card(target, state: FSMContext, *, edit: bool) -> None:
    data = await state.get_data()
    card = _photo_card(data)
    if card is None:
        return
    pid, ti = int(data["proposal_id"]), int(data["ti"])
    await state.set_state(ProposalSG.photo_card)
    text = _photo_card_text(
        card,
        foot=(
            f"🧰 Карточка попадёт в черновик шаблона. "
            f"Живая программа не меняется, пока все не проголосуют «да»."
        ),
    )
    kb = _photo_draft_kb(card, pid=pid, ti=ti)
    if edit and hasattr(target, "edit_text"):
        await safe_edit_text(target, text, reply_markup=kb)
    else:
        await target.answer(text, reply_markup=kb)


async def _offer_photo_matches(target, state: FSMContext, *, edit: bool, who) -> None:
    data = await state.get_data()
    card = _photo_card(data)
    if card is None:
        return
    matches = await _photo_match_list(who, card)
    if not matches:
        await state.update_data(repl_had_matches=False, repl_match_list=None)
        await _show_photo_card(target, state, edit=edit)
        return
    await state.update_data(
        repl_had_matches=True,
        repl_match_list=[[int(i), str(lab)] for i, lab in matches],
    )
    await _show_photo_matches(target, state, matches, edit=edit)


async def _save_into_draft(actor, state: FSMContext, *, item_fields: dict) -> str | dict | None:
    """Write one exercise into the proposal draft. Error string, or a template render dict."""
    data = await state.get_data()
    pid = data.get("proposal_id")
    ti = data.get("ti")
    if pid is None or ti is None or actor.from_user is None:
        return "Черновик потерялся. Открой шаблон снова."
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, actor.from_user.id, actor.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, int(pid), user.id)
        if err or row is None:
            return err or "Нет черновика"
        draft = parse_draft(row.draft_json)
        msg = add_exercise(
            draft,
            int(ti),
            item_fields["name"],
            int(item_fields["target_sets"]),
            int(item_fields["target_reps_min"]),
            int(item_fields["target_reps_max"]),
            float(item_fields["weight_step"]),
            machine_name=item_fields.get("machine_name"),
            muscle_groups=item_fields.get("muscle_groups"),
            superset_pair_key=item_fields.get("superset_pair_key"),
            bodyweight=bool(item_fields.get("bodyweight")),
            timed=bool(item_fields.get("timed")),
        )
        if msg:
            return msg
        row.draft_json = dump_draft(draft)
        await session.commit()
        text = render_template(draft, int(ti))
        names = [
            str(ex.get("name") or "упр.")
            for ex in draft["templates"][int(ti)].get("exercises") or []
        ]
        added = item_fields["name"]
    # The caller edits the tapped message into the template card.
    # Do not edit the remembered photo-hint message and do not clear
    # the photo FSM until that edit has succeeded.
    return {
        "ok": True,
        "text": text,
        "names": names,
        "pid": int(pid),
        "ti": int(ti),
        "added": added,
    }


@priv.callback_query(F.data == "prop:phcard")
async def prop_photo_card(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    if _photo_card(await state.get_data()) is None:
        await callback.answer("Карточка потерялась, пришли фото снова", show_alert=True)
        return
    await _show_photo_card(callback.message, state, edit=True)
    await callback.answer()


@priv.callback_query(F.data == "prop:phmatches")
async def prop_photo_back_matches(callback: CallbackQuery, state: FSMContext) -> None:
    """Old cards sent Back here. Edit this same message into the template."""
    if callback.message is None or callback.from_user is None:
        return
    data = await state.get_data()
    pid, ti = data.get("proposal_id"), data.get("ti")
    if pid is None or ti is None:
        await callback.answer(
            "Открой шаблон в черновике ещё раз",
            show_alert=True,
        )
        return
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        row, err = await _author_draft(session, int(pid), user.id)
        if err or row is None:
            await callback.answer(err or "Нет черновика", show_alert=True)
            return
        draft = parse_draft(row.draft_json)
        if not (0 <= int(ti) < len(draft["templates"])):
            await callback.answer("Нет такого шаблона", show_alert=True)
            return
        names = [
            str(ex.get("name") or "упр.")
            for ex in draft["templates"][int(ti)].get("exercises") or []
        ]
        body = render_template(draft, int(ti))
    await safe_edit_text(
        callback.message,
        body,
        reply_markup=proposal_template_kb(int(pid), int(ti), names),
    )
    await state.clear()
    await callback.answer()


async def _paint_photo_template(callback: CallbackQuery, state: FSMContext, note) -> None:
    """Turn the message the user just tapped into the draft template card."""
    if callback.message is None:
        return
    if not isinstance(note, dict) or not note.get("ok"):
        msg = note if isinstance(note, str) and note else "Не вышло"
        await callback.answer(msg, show_alert=True)
        return
    await safe_edit_text(
        callback.message,
        note["text"],
        reply_markup=proposal_template_kb(int(note["pid"]), int(note["ti"]), list(note["names"])),
    )
    await state.clear()
    await callback.answer("В черновик")


@priv.callback_query(F.data.regexp(r"^prop:phk:\d+(?::\d+:\d+)?$"))
async def prop_photo_take(callback: CallbackQuery, state: FSMContext) -> None:
    """Pick an existing archive card into the draft. Does not touch the live program."""
    if callback.message is None or callback.from_user is None or callback.data is None:
        return
    parts = callback.data.split(":")
    arch_id = int(parts[-1])
    if len(parts) >= 5:
        await state.update_data(proposal_id=int(parts[-3]), ti=int(parts[-2]))
    async with SessionLocal() as session:
        item = await session.get(ExerciseArchive, arch_id)
        if item is None:
            await callback.answer("Нет в архиве", show_alert=True)
            return
        fields = {
            "name": item.name,
            "target_sets": int(item.target_sets or 3),
            "target_reps_min": int(item.target_reps_min or 8),
            "target_reps_max": int(item.target_reps_max or 12),
            "weight_step": float(item.weight_step or 2.5),
            "machine_name": getattr(item, "machine_name", None),
            "muscle_groups": getattr(item, "muscle_groups", None),
            "superset_pair_key": getattr(item, "superset_pair_key", None),
            "bodyweight": bool(getattr(item, "bodyweight", False))
            and not bool(getattr(item, "timed", False)),
            "timed": bool(getattr(item, "timed", False)),
        }
    note = await _save_into_draft(callback, state, item_fields=fields)
    await _paint_photo_template(callback, state, note)


@priv.callback_query(F.data == "prop:phsave")
async def prop_photo_save(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    card = _photo_card(await state.get_data())
    if card is None or not card.name or card.name == "?":
        await callback.answer("Сначала задай название", show_alert=True)
        return
    fields = {
        "name": card.name,
        "target_sets": int(card.target_sets or 3),
        "target_reps_min": int(card.target_reps_min or 8),
        "target_reps_max": int(card.target_reps_max or 12),
        "weight_step": float(card.weight_step or 2.5),
        "machine_name": card.machine_name,
        "muscle_groups": card.muscle_groups_json(),
        "bodyweight": bool(card.bodyweight),
        "timed": bool(getattr(card, "timed", False)),
    }
    note = await _save_into_draft(callback, state, item_fields=fields)
    await _paint_photo_template(callback, state, note)


@priv.callback_query(F.data == "prop:phbw")
async def prop_photo_bw(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    data = await state.get_data()
    raw = dict(data.get("repl_draft") or {})
    if not raw:
        await callback.answer("Карточка потерялась", show_alert=True)
        return
    raw["bodyweight"] = not bool(raw.get("bodyweight"))
    if raw["bodyweight"]:
        raw["timed"] = False
    await state.update_data(repl_draft=raw)
    await _show_photo_card(callback.message, state, edit=True)
    await callback.answer("Свой вес" if raw["bodyweight"] else "Внешний вес")


@priv.callback_query(F.data == "prop:phtime")
async def prop_photo_timed(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    data = await state.get_data()
    raw = dict(data.get("repl_draft") or {})
    if not raw:
        await callback.answer("Карточка потерялась", show_alert=True)
        return
    raw["timed"] = not bool(raw.get("timed"))
    if raw["timed"]:
        raw["bodyweight"] = False
    await state.update_data(repl_draft=raw)
    await _show_photo_card(callback.message, state, edit=True)
    await callback.answer("На время" if raw["timed"] else "Повторы")


_PHOTO_FIELD_PROMPTS = {
    "name": "Новое название:",
    "mach": "Тренажёр (бренд/тип), или «-» чтобы очистить:",
    "tgt": "Цель: подходы повторы_мин повторы_макс [шаг_кг]\nПример: 3 8 12 2.5",
}


@priv.callback_query(F.data.in_({"prop:phf:name", "prop:phf:mach", "prop:phf:tgt"}))
async def prop_photo_field_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.data is None:
        return
    if _photo_card(await state.get_data()) is None:
        await callback.answer("Карточка потерялась, пришли фото снова", show_alert=True)
        return
    field = callback.data.split(":")[-1]
    await state.update_data(repl_field=field)
    await state.set_state(ProposalSG.photo_field)
    await callback.message.answer(_PHOTO_FIELD_PROMPTS[field])
    await callback.answer()


def _parse_photo_targets(text: str):
    parts = text.replace(",", ".").split()
    try:
        sets = int(parts[0])
        rmin = int(parts[1])
        rmax = int(parts[2]) if len(parts) > 2 else rmin
        step = float(parts[3]) if len(parts) > 3 else 2.5
    except (ValueError, IndexError):
        return None
    if sets < 1 or rmin < 1 or rmax < rmin or step < 0:
        return None
    return sets, rmin, rmax, step


@priv.message(ProposalSG.photo_field)
async def prop_photo_field_save(message: Message, state: FSMContext) -> None:
    raw = " ".join((message.text or "").split())
    data = await state.get_data()
    field = data.get("repl_field")
    draft = dict(data.get("repl_draft") or {})
    if not draft or field not in _PHOTO_FIELD_PROMPTS:
        await message.answer("Карточка потерялась, пришли фото снова.")
        return
    if field == "name":
        if len(raw) < 2:
            await message.answer("Название хотя бы из 2 символов.")
            return
        draft["name"] = raw[:128]
        from app.services.timed_migrate import name_looks_timed

        if name_looks_timed(draft["name"]):
            draft["timed"] = True
            draft["bodyweight"] = False
    elif field == "mach":
        draft["machine_name"] = None if raw.lower() in {"-", "—", "нет", ""} else raw[:128]
    else:
        parsed = _parse_photo_targets(raw)
        if not parsed:
            await message.answer("Формат: 3 8 12 2.5")
            return
        (
            draft["target_sets"],
            draft["target_reps_min"],
            draft["target_reps_max"],
            draft["weight_step"],
        ) = parsed
    await state.update_data(repl_draft=draft, repl_field=None)
    if field in {"name", "mach"}:
        await _offer_photo_matches(message, state, edit=False, who=message)
    else:
        await _show_photo_card(message, state, edit=False)


@priv.callback_query(F.data == "prop:phmus")
async def prop_photo_muscles(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    await _render_photo_muscles(callback.message, state, 0)
    await callback.answer()


async def _render_photo_muscles(message: Message, state: FSMContext, zone_idx: int) -> None:
    from app.data.muscle_groups import format_muscles_ru
    from app.keyboards import muscle_groups_kb

    data = await state.get_data()
    keys = list((data.get("repl_draft") or {}).get("muscle_groups") or [])
    await state.set_state(ProposalSG.photo_card)
    await safe_edit_text(
        message,
        f"💪 Мышцы: {format_muscles_ru(keys)}\n<i>Первая отмеченная = основная.</i>",
        reply_markup=muscle_groups_kb(
            selected=keys,
            zone_idx=zone_idx,
            callback_prefix="prop:phm",
            back_cb="prop:phcard",
        ),
    )


@priv.callback_query(F.data.startswith("prop:phm:"))
async def prop_photo_muscles_action(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.data is None:
        return
    from app.data.muscle_groups import MUSCLE_KEYS, MUSCLE_ZONES

    parts = callback.data.split(":")
    action = parts[2]
    if action == "done":
        await _show_photo_card(callback.message, state, edit=True)
        await callback.answer()
        return
    data = await state.get_data()
    draft = dict(data.get("repl_draft") or {})
    if not draft:
        await callback.answer("Карточка потерялась", show_alert=True)
        return
    arg = int(parts[3])
    if action == "z":
        await _render_photo_muscles(callback.message, state, arg)
        await callback.answer()
        return
    key = MUSCLE_KEYS[arg]
    keys = list(draft.get("muscle_groups") or [])
    if key in keys:
        keys.remove(key)
    else:
        keys.append(key)
    draft["muscle_groups"] = keys
    await state.update_data(repl_draft=draft)
    zone_idx = next((i for i, (_, zk) in enumerate(MUSCLE_ZONES) if key in zk), 0)
    await _render_photo_muscles(callback.message, state, zone_idx)
    await callback.answer()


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
            from app.services.program_vote import is_program_vote_enabled

            vote_on = await is_program_vote_enabled(session)
            chat = await active_group_for_crew(session, row.crew_id)
            row.diff_json = json.dumps(diff, ensure_ascii=False)
            if not vote_on:
                # Voting off → apply immediately, optionally notify group
                await apply_draft(session, row, user.id)
                row.status = "accepted"
                touch(row)
                await session.commit()
                if chat is not None:
                    try:
                        who = ui.esc(user.display_name or f"#{user.id}")
                        await bot.send_message(
                            int(chat.chat_id),
                            f"{ui.ICO_DONE} <b>Программа обновлена</b> ({who})\n\n"
                            f"{ui.esc((blurb or '')[:1500])}",
                            parse_mode="HTML",
                        )
                    except Exception as exc:
                        logger.warning(
                            "proposal direct notify failed: %s", type(exc).__name__
                        )
                await safe_edit_text(
                    callback.message,
                    "Голосование выкл. — программа применена сразу.",
                    reply_markup=program_advice_kb(),
                )
                return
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
            post = render_post(blurb, voters, {})
        try:
            sent = await bot.send_message(
                chat_id, post, reply_markup=proposal_vote_kb(pid), parse_mode="HTML"
            )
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
    out: dict[int, str] = {}
    for row in rows:
        vote = str(row.vote)
        if vote == "yes" and bool(getattr(row, "stale", False)):
            out[int(row.user_id)] = "yes_stale"
        else:
            out[int(row.user_id)] = vote
    return out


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
            parse_mode="HTML",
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
            session.add(
                ProgramProposalVote(
                    proposal_id=pid, user_id=user.id, vote=choice, stale=False
                )
            )
        else:
            existing.vote = choice
            existing.stale = False
        await session.commit()
        vote_rows = (
            await session.execute(
                select(ProgramProposalVote).where(ProgramProposalVote.proposal_id == pid)
            )
        ).scalars().all()
        votes = _vote_map(list(vote_rows))
        complete = _votes_all_cast(voters, votes)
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
                complete_now = _votes_all_cast(voters, final_votes)
                if not complete_now:
                    proposal.status = "voting"
                    final_status = "voting"
                elif _votes_unanimous_yes(voters, final_votes):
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


@priv.callback_query(F.data == "adm:proposals:vote")
async def adm_proposals_vote_toggle(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    from app.services.program_vote import (
        is_program_vote_enabled,
        set_program_vote_enabled,
    )

    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Admin"
        )
        if not can_open_admin(user):
            await callback.answer("Нет доступа", show_alert=True)
            return
        on = await is_program_vote_enabled(session)
        await set_program_vote_enabled(session, not on)
        await session.commit()
    await callback.answer(
        "Голосования " + ("выкл" if on else "вкл"),
        show_alert=False,
    )
    # Reuse list renderer
    callback.data = "adm:proposals"
    await adm_proposals(callback)


@priv.callback_query(F.data.regexp(r"^adm:proposals(?::\d+)?$"))
async def adm_proposals(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    # Don't match adm:proposals:vote (handled above)
    if callback.data == "adm:proposals:vote":
        return
    from app.services.program_vote import is_program_vote_enabled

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
        vote_on = await is_program_vote_enabled(session)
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
    mode = (
        "🗳 Голосования <b>вкл</b> — Apply уходит в чат тусовки."
        if vote_on
        else "⚡️ Голосования <b>выкл</b> — Apply сразу меняет программу."
    )
    lines = [f"{ui.b(ui.BTN_ADM_PROPOSALS)}", mode, "<i>Время — МСК.</i>", ""]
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
        reply_markup=admin_proposals_kb(
            buttons, offset=offset, has_next=has_next, vote_enabled=vote_on
        ),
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
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=admin_proposal_detail_kb(row.id, status=row.status),
    )
    await callback.answer()


async def _admin_load_voting_proposal(
    session, pid: int
) -> ProgramProposal | None:
    return (
        await session.execute(
            select(ProgramProposal)
            .where(ProgramProposal.id == pid)
            .options(
                selectinload(ProgramProposal.crew),
                selectinload(ProgramProposal.votes),
            )
        )
    ).scalar_one_or_none()


@priv.callback_query(F.data.regexp(r"^adm:prop:forceyes:\d+$"))
async def adm_prop_force_yes_ask(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    pid = int(callback.data.rsplit(":", 1)[-1])
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Admin"
        )
        if not can_open_admin(user):
            await callback.answer("Нет доступа", show_alert=True)
            return
        row = await _admin_load_voting_proposal(session, pid)
        if row is None or row.status != "voting":
            await callback.answer("Голосование не активно", show_alert=True)
            return
        crew = row.crew.name if row.crew else "тусовка"
    await safe_edit_text(
        callback.message,
        (
            f"{ui.b(f'Форс-принятие #{pid}')}\n"
            f"Тусовка: {ui.esc(crew)}\n\n"
            "Применить программу <b>сейчас</b>, даже если кто-то ещё не голосовал?\n"
            "В чат уйдёт пометка, что принял админ."
        ),
        reply_markup=admin_proposal_force_confirm_kb(pid, accept=True),
    )
    await callback.answer()


@priv.callback_query(F.data.regexp(r"^adm:prop:forceno:\d+$"))
async def adm_prop_force_no_ask(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    pid = int(callback.data.rsplit(":", 1)[-1])
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Admin"
        )
        if not can_open_admin(user):
            await callback.answer("Нет доступа", show_alert=True)
            return
        row = await _admin_load_voting_proposal(session, pid)
        if row is None or row.status != "voting":
            await callback.answer("Голосование не активно", show_alert=True)
            return
        crew = row.crew.name if row.crew else "тусовка"
    await safe_edit_text(
        callback.message,
        (
            f"{ui.b(f'Форс-отклонение #{pid}')}\n"
            f"Тусовка: {ui.esc(crew)}\n\n"
            "Закрыть голосование <b>без</b> применения программы?\n"
            "В чат уйдёт пометка, что отклонил админ."
        ),
        reply_markup=admin_proposal_force_confirm_kb(pid, accept=False),
    )
    await callback.answer()


@priv.callback_query(F.data.regexp(r"^adm:prop:forceyesok:\d+$"))
@priv.callback_query(F.data.regexp(r"^adm:prop:forcenook:\d+$"))
async def adm_prop_force_do(callback: CallbackQuery, bot: Bot) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    parts = callback.data.split(":")
    # adm:prop:forceyesok:12  /  adm:prop:forcenook:12
    action = parts[2]
    pid = int(parts[3])
    accept = action == "forceyesok"

    footer: str | None = None
    final_votes: dict[int, str] = {}
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Admin"
        )
        if not can_open_admin(user):
            await callback.answer("Нет доступа", show_alert=True)
            return
        try:
            await callback.answer("Применяю…" if accept else "Закрываю…")
        except Exception:
            pass
        async with session.begin():
            result = await force_close_proposal(
                session,
                pid,
                accept=accept,
                actor_user_id=int(user.id),
                admin_label=user.display_name or "админ",
            )
            if not result.get("ok"):
                await safe_edit_text(
                    callback.message,
                    result.get("error") or "Голосование уже закрыто или не найдено.",
                    reply_markup=admin_proposal_detail_kb(pid),
                )
                return
            footer = result.get("footer")
            final_votes = dict(result.get("votes") or {})
        proposal_fresh = await session.get(ProgramProposal, pid)

    if proposal_fresh is not None and footer:
        await _refresh_vote_message(bot, proposal_fresh, final_votes, footer)

    done = (
        f"{ui.ICO_DONE} Предложение #{pid} принято и применено."
        if accept
        else f"{ui.ICO_DONE} Предложение #{pid} отклонено без применения."
    )
    await safe_edit_text(
        callback.message,
        done,
        reply_markup=admin_proposal_detail_kb(pid, status="accepted" if accept else "rejected"),
    )
