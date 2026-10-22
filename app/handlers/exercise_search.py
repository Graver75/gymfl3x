"""Smart AI exercise search — shared across workout / proposal / admin flows."""

from __future__ import annotations

import logging
from typing import Any

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from app import ui_copy as ui
from app.db.session import SessionLocal
from app.filters import PrivateChat
from app.services.archive import list_archive_visible, upsert_archive
from app.services.crew import fix_active_crew
from app.services.exercise_search import (
    SearchVariant,
    format_results_list,
    format_variant_card,
    search_exercises,
)
from app.services.telegram_safe import safe_edit_text
from app.services.users import get_or_create_user
from app.states import ExerciseSearchSG
from app.ui_buttons import btn, ok

logger = logging.getLogger("gymflex.exercise_search")

router = Router(name="exercise_search")
router.message.filter(PrivateChat())
router.callback_query.filter(PrivateChat())


def _results_kb(variants: list[SearchVariant]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for i, v in enumerate(variants[:8]):
        mark = "📦 " if v.matched_archive_id else ""
        label = f"{i + 1}. {mark}{v.draft.name}"
        if len(label) > 58:
            label = label[:57] + "…"
        rows.append([btn(label, f"xs:v:{i}")])
    rows.append([btn(ui.BTN_EX_SEARCH_AGAIN, "xs:again")])
    rows.append([btn(ui.BTN_BACK, "xs:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _variant_kb(index: int, *, total: int) -> InlineKeyboardMarkup:
    nav: list[InlineKeyboardButton] = []
    if index > 0:
        nav.append(InlineKeyboardButton(text=ui.ICO_PREV, callback_data=f"xs:v:{index - 1}"))
    nav.append(
        InlineKeyboardButton(text=f"{index + 1}/{total}", callback_data="adm:noop")
    )
    if index + 1 < total:
        nav.append(InlineKeyboardButton(text=ui.ICO_NEXT, callback_data=f"xs:v:{index + 1}"))
    rows: list[list[InlineKeyboardButton]] = []
    if nav:
        rows.append(nav)
    rows.append([ok(ui.BTN_EX_SEARCH_TAKE, f"xs:take:{index}")])
    rows.append([btn(ui.BTN_EX_SEARCH_AGAIN, "xs:again")])
    rows.append([btn(ui.BTN_BACK, "xs:list")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _prompt_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[btn(ui.BTN_BACK, "xs:back")]]
    )


def _variants_from_fsm(data: dict) -> list[SearchVariant]:
    raw = data.get("xs_results") or []
    out: list[SearchVariant] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        v = SearchVariant.from_fsm(item if isinstance(item, dict) else None)
        if v is not None:
            out.append(v)
    return out


async def _detect_ctx(state: FSMContext) -> dict[str, Any]:
    """Build xs_ctx from current FSM / known flow markers."""
    data = await state.get_data()
    existing = data.get("xs_ctx")
    if isinstance(existing, dict) and existing.get("flow"):
        return dict(existing)

    # Proposal add menu
    if data.get("proposal_id") is not None and data.get("ti") is not None:
        return {
            "flow": "prop",
            "pid": int(data["proposal_id"]),
            "ti": int(data["ti"]),
        }

    # Admin template add
    tpl_id = data.get("xs_tpl_id") or data.get("tpl_id")
    if tpl_id is not None and not data.get("session_id"):
        return {"flow": "adm_tpl", "tpl_id": int(tpl_id)}

    # Admin «Мои упражнения»
    if data.get("xs_flow") == "myex":
        return {"flow": "myex"}

    # Free / build-day session without an explicit card_mode → arch
    if data.get("free_session") and not data.get("card_mode"):
        return {"flow": "wo", "mode": "arch"}

    mode = data.get("card_mode") or "repl"
    if mode not in {"add_today", "add_prog", "arch", "repl"}:
        mode = "repl"
    return {"flow": "wo", "mode": mode}


async def _start_search_prompt(
    target,
    state: FSMContext,
    *,
    edit: bool,
    ctx: dict[str, Any] | None = None,
) -> None:
    if ctx is None:
        ctx = await _detect_ctx(state)
    await state.update_data(
        xs_ctx=ctx,
        xs_results=None,
        xs_query=None,
    )
    await state.set_state(ExerciseSearchSG.query)
    text = (
        f"🔎 {ui.b('Поиск упражнения')}\n\n"
        "Напиши название или движение, например:\n"
        "<code>Жим гантелей сидя</code>\n\n"
        "<i>ИИ предложит несколько карточек-разновидностей.</i>"
    )
    if edit and hasattr(target, "edit_text"):
        await safe_edit_text(target, text, reply_markup=_prompt_kb())
    else:
        msg = target if isinstance(target, Message) else getattr(target, "message", target)
        await msg.answer(text, reply_markup=_prompt_kb())


@router.callback_query(F.data == "xs:start")
async def xs_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    # From admin «Мои» list the keyboard has no flow markers — flag it
    data = await state.get_data()
    if (
        not data.get("session_id")
        and data.get("proposal_id") is None
        and not data.get("xs_tpl_id")
        and not data.get("tpl_id")
        and not data.get("card_mode")
        and data.get("xs_flow") != "myex"
    ):
        # Likely opened from adm:myex list (search button on that screen)
        await state.update_data(xs_flow="myex")
    ctx = await _detect_ctx(state)
    await _start_search_prompt(callback.message, state, edit=True, ctx=ctx)
    await callback.answer()


@router.callback_query(F.data == "xs:again")
async def xs_again(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    data = await state.get_data()
    ctx = data.get("xs_ctx") if isinstance(data.get("xs_ctx"), dict) else None
    await _start_search_prompt(callback.message, state, edit=True, ctx=ctx)
    await callback.answer()


@router.message(ExerciseSearchSG.query, F.text)
async def xs_query_text(message: Message, state: FSMContext) -> None:
    if message.from_user is None or not message.text:
        return
    query = message.text.strip()
    if query.startswith("/"):
        return
    wait = await message.answer("🔎 Ищу варианты…")
    data = await state.get_data()
    ctx = data.get("xs_ctx") if isinstance(data.get("xs_ctx"), dict) else await _detect_ctx(state)

    async with SessionLocal() as session:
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
        known = [
            {"name": a.name, "machine_name": a.machine_name} for a in visible[:40]
        ]
        user_id = user.id
        crew_id = user.active_crew_id
        user_label = user.display_name or message.from_user.full_name

    variants, err = await search_exercises(
        query,
        user_id=user_id,
        user_label=user_label,
        viewer_user_id=user_id,
        crew_id=crew_id,
        known_cards=known,
    )
    if err and not variants:
        await wait.edit_text(
            f"🔎 {ui.b('Поиск')}\n\n{ui.esc(err)}",
            reply_markup=_prompt_kb(),
        )
        return

    await state.update_data(
        xs_ctx=ctx,
        xs_query=query,
        xs_results=[v.to_fsm() for v in variants],
    )
    await state.set_state(ExerciseSearchSG.results)
    text = format_results_list(query, variants)
    if err:
        text = f"{text}\n\n<i>{ui.esc(err)}</i>"
    await wait.edit_text(text, reply_markup=_results_kb(variants))


@router.callback_query(ExerciseSearchSG.results, F.data == "xs:list")
@router.callback_query(F.data == "xs:list")
async def xs_list(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    data = await state.get_data()
    variants = _variants_from_fsm(data)
    query = str(data.get("xs_query") or "")
    await state.set_state(ExerciseSearchSG.results)
    await safe_edit_text(
        callback.message,
        format_results_list(query, variants),
        reply_markup=_results_kb(variants),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("xs:v:"))
async def xs_view(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.data is None:
        return
    idx = int(callback.data.split(":")[-1])
    data = await state.get_data()
    variants = _variants_from_fsm(data)
    if not variants or idx < 0 or idx >= len(variants):
        await callback.answer("Список устарел — поищи снова", show_alert=True)
        return
    await state.set_state(ExerciseSearchSG.results)
    await safe_edit_text(
        callback.message,
        format_variant_card(variants[idx], index=idx, total=len(variants)),
        reply_markup=_variant_kb(idx, total=len(variants)),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("xs:take:"))
async def xs_take(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None or callback.data is None:
        return
    idx = int(callback.data.split(":")[-1])
    data = await state.get_data()
    variants = _variants_from_fsm(data)
    if not variants or idx < 0 or idx >= len(variants):
        await callback.answer("Список устарел — поищи снова", show_alert=True)
        return
    variant = variants[idx]
    ctx = data.get("xs_ctx") if isinstance(data.get("xs_ctx"), dict) else {}
    flow = str(ctx.get("flow") or "wo")

    arch_id = variant.matched_archive_id
    if arch_id is None:
        async with SessionLocal() as session:
            user = await get_or_create_user(
                session,
                callback.from_user.id,
                callback.from_user.full_name or "Athlete",
            )
            await fix_active_crew(session, user)
            d = variant.draft
            item = await upsert_archive(
                session,
                d.name,
                owner_user_id=user.id,
                target_sets=d.target_sets,
                target_reps_min=d.target_reps_min,
                target_reps_max=d.target_reps_max,
                weight_step=d.weight_step,
                machine_name=d.machine_name,
                muscle_groups=d.muscle_groups_json(),
                bodyweight=d.bodyweight,
                overwrite_targets=True,
                overwrite_machine=True,
                overwrite_muscle_groups=True,
                overwrite_bodyweight=True,
            )
            if item is None:
                await callback.answer("Не удалось сохранить", show_alert=True)
                return
            await session.commit()
            await session.refresh(item)
            arch_id = item.id

    # Clear search UI state but keep flow FSM data the destination needs
    await state.update_data(
        xs_results=None,
        xs_query=None,
        xs_ctx=None,
        xs_flow=None,
    )

    if flow == "prop":
        from app.handlers.proposal import apply_archive_to_proposal

        pid = int(ctx.get("pid") or data.get("proposal_id") or 0)
        ti = int(ctx.get("ti") or data.get("ti") or 0)
        await apply_archive_to_proposal(
            callback, state, pid=pid, ti=ti, arch_id=int(arch_id)
        )
        return

    if flow == "adm_tpl":
        from app.handlers.admin import _admin_user, apply_archive_to_template

        actor = await _admin_user(
            callback.from_user.id, callback.from_user.full_name or "Admin"
        )
        if not actor:
            await callback.answer("Нет доступа", show_alert=True)
            return
        tpl_id = int(ctx.get("tpl_id") or data.get("xs_tpl_id") or data.get("tpl_id") or 0)
        await apply_archive_to_template(
            callback, actor=actor, tpl_id=tpl_id, arch_id=int(arch_id)
        )
        return

    if flow == "myex":
        from app.data.muscle_groups import format_muscles_ru, parse_muscle_groups
        from app.db.models import ExerciseArchive
        from app.handlers.admin import _admin_user
        from app.keyboards import archive_item_kb

        actor = await _admin_user(
            callback.from_user.id, callback.from_user.full_name or "Admin"
        )
        if not actor:
            await callback.answer("Нет доступа", show_alert=True)
            return
        async with SessionLocal() as session:
            item = await session.get(ExerciseArchive, int(arch_id))
            if not item:
                await callback.answer("Нет карточки", show_alert=True)
                return
            muscles = format_muscles_ru(parse_muscle_groups(item.muscle_groups))
            text = (
                f"✅ {ui.b('В «Мои упражнения»')}\n\n"
                f"{ui.b(item.name)}\n"
                f"Тренажёр: {ui.esc(item.machine_name or '—')}\n"
                f"Мышцы: {ui.esc(muscles)}\n"
                f"Цель: {item.target_sets}×{item.target_reps_min}-{item.target_reps_max}"
            )
            item_id = item.id
        await state.update_data(xs_flow="myex")
        await safe_edit_text(
            callback.message,
            text,
            reply_markup=archive_item_kb(item_id, back="adm:myex"),
        )
        await callback.answer("Сохранено")
        return

    # Workout flows
    mode = str(ctx.get("mode") or data.get("card_mode") or "repl")
    await state.update_data(card_mode=mode)
    from app.handlers.workout import _apply_replacement

    await _apply_replacement(callback, state, int(arch_id))


@router.callback_query(F.data == "xs:back")
async def xs_back(callback: CallbackQuery, state: FSMContext) -> None:
    """Return to the flow's source menu."""
    if callback.message is None:
        return
    data = await state.get_data()
    ctx = data.get("xs_ctx") if isinstance(data.get("xs_ctx"), dict) else {}
    flow = str(ctx.get("flow") or "")
    await state.update_data(xs_results=None, xs_query=None, xs_ctx=None, xs_flow=None)

    if flow == "prop":
        from app.handlers.proposal import _add_pool_kb, _add_pool_text

        pid = int(ctx.get("pid") or data.get("proposal_id") or 0)
        ti = int(ctx.get("ti") or data.get("ti") or 0)
        await state.update_data(proposal_id=pid, ti=ti, mode="add")
        await state.set_state(None)
        await safe_edit_text(
            callback.message,
            _add_pool_text(),
            reply_markup=_add_pool_kb(pid, ti),
        )
        await callback.answer()
        return

    if flow == "adm_tpl":
        from app.keyboards import admin_ex_add_menu_kb

        tpl_id = int(ctx.get("tpl_id") or data.get("xs_tpl_id") or data.get("tpl_id") or 0)
        await state.set_state(None)
        await safe_edit_text(
            callback.message,
            f"➕ {ui.b('Добавить упражнение')}\n\n"
            "Найди через поиск, возьми из «Мои»/архива, сфоткай или заведи новое.",
            reply_markup=admin_ex_add_menu_kb(tpl_id),
        )
        await callback.answer()
        return

    if flow == "myex":
        from app.handlers.admin import _admin_user
        from app.keyboards import archive_list_kb
        from app.services.archive import list_archive

        actor = await _admin_user(
            callback.from_user.id if callback.from_user else 0,
            (callback.from_user.full_name if callback.from_user else None) or "Admin",
        )
        if not actor:
            await callback.answer("Нет доступа", show_alert=True)
            return
        async with SessionLocal() as session:
            items = await list_archive(session, owner_user_id=actor.id)
        await state.clear()
        await safe_edit_text(
            callback.message,
            f"{ui.b(ui.BTN_ADM_MY_EX)}\nТвой личный пул.",
            reply_markup=archive_list_kb(items, 0, prefix="adm:myex"),
        )
        await callback.answer()
        return

    # Workout: reopen mode menu
    from app.keyboards import workout_replace_menu_kb
    from app.states import WorkoutSG

    mode = str(ctx.get("mode") or data.get("card_mode") or "repl")
    if data.get("free_session") and mode not in {"add_today", "add_prog", "repl"}:
        mode = "arch"
    await state.update_data(card_mode=mode)
    await state.set_state(WorkoutSG.pick_replace)
    if mode == "add_today":
        text = (
            f"➕ {ui.b('Добавить на сегодня')}\n\n"
            "Найди через поиск, возьми из «Мои»/архива, сфоткай или заведи новое."
        )
    elif mode == "add_prog":
        text = (
            f"📌 {ui.b('Добавить в программу')}\n\n"
            "Найди через поиск, возьми из «Мои»/архива, сфоткай или заведи новое."
        )
    elif mode == "arch":
        text = (
            f"🧰 {ui.b('Мои упражнения')}\n\n"
            "Найди через поиск, возьми из «Мои»/архива, сфоткай или заведи новое."
        )
    else:
        src = data.get("replace_source_name") or "упражнение"
        text = (
            f"🔄 {ui.b('Замена на эту тренировку')}\n"
            f"<i>вместо {ui.esc(src)}</i>\n\n"
            "Найди через поиск, возьми из «Мои»/архива, сфоткай или заведи новое."
        )
    await safe_edit_text(
        callback.message, text, reply_markup=workout_replace_menu_kb(mode=mode)
    )
    await callback.answer()
