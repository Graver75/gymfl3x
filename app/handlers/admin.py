from __future__ import annotations

import re
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app import ui_copy as ui
from app.config import get_settings
from app.db.models import (
    ExerciseArchive,
    ExerciseStrengthStandard,
    GroupChat,
    ScheduleDay,
    TemplateExercise,
    User,
    UserExerciseState,
    WorkoutTemplate,
)
from app.db.session import SessionLocal
from app.filters import PrivateChat
from app.ui_buttons import btn
from app.keyboards import (
    admin_backup_detail_kb,
    admin_backup_history_kb,
    admin_backup_hour_kb,
    admin_backup_keep_kb,
    admin_backups_kb,
    admin_chats_kb,
    admin_crew_detail_kb,
    admin_crew_move_confirm_kb,
    admin_crew_move_dest_kb,
    admin_crew_move_users_kb,
    admin_crews_kb,
    admin_hours_kb,
    admin_crew_quota_kb,
    admin_quota_kb,
    admin_ranks_global_kb,
    admin_retention_kb,
    admin_snapshot_kb,
    admin_compose_cancel_kb,
    admin_level_detail_kb,
    admin_levels_kb,
    admin_menu_kb,
    admin_nn_load_kb,
    admin_users_kb,
    admin_ex_add_menu_kb,
    archive_item_kb,
    archive_list_kb,
    archive_pick_kb,
    machine_photo_confirm_kb,
    current_exercises_kb,
    exercise_delete_confirm_kb,
    exercise_edit_kb,
    exercise_move_kb,
    main_menu,
    muscle_groups_kb,
    rotation_editor_kb,
    schedule_kb,
    schedule_mode_kb,
    schedule_pick_template_kb,
    template_detail_kb,
    template_delete_confirm_kb,
    templates_list_kb,
)
from app.services.archive import (
    add_exercise_to_template,
    find_archive_for_name,
    list_archive,
    list_archive_visible,
    list_instances_by_name,
    list_pool,
    name_key,
    rename_archive_item,
    set_bodyweight_for_exercise_name,
    set_timed_for_exercise_name,
    set_machine_for_exercise_name,
    set_muscle_groups_for_exercise_name,
    set_pair_key_for_exercise_name,
    sync_catalog,
    upsert_archive,
)
from app.services.group_chats import format_chats_report, refresh_destinations
from app.services.program_changelog import log_program_change
from app.services.reminders import WEEKDAY_NAMES
from app.services.strength_levels import (
    LEVEL_LABELS,
    list_standards,
    reset_standard_to_seed,
    set_thresholds,
    sync_standards_from_catalog,
    thresholds_for,
)
from app.services.telegram_safe import safe_edit_text, typing_indicator
from app.services.users import get_or_create_user
from app.states import AdminSG

router = Router(name="admin")
router.message.filter(PrivateChat())
router.callback_query.filter(PrivateChat())


async def _load_staff(telegram_id: int, full_name: str) -> User | None:
    """Full admin or program admin (templates / archive / schedule / current)."""
    async with SessionLocal() as session:
        user = await get_or_create_user(session, telegram_id, full_name)
        settings = get_settings()
        if telegram_id in settings.admin_telegram_ids and not user.is_admin:
            user.is_admin = True
            await session.commit()
        if not (user.is_admin or user.is_program_admin):
            return None
        session.expunge(user)
        return user


async def _full_admin(telegram_id: int, full_name: str) -> User | None:
    """Only full admin (hours / users / missing / athletes history)."""
    user = await _load_staff(telegram_id, full_name)
    if not user or not user.is_admin:
        return None
    return user


# Back-compat alias used during migration of call sites
_admin_user = _load_staff


async def _deny(message: Message) -> None:
    await message.answer("Нет доступа к админке.")


def _ex_back_from_data(data: dict, template_id: int) -> str:
    back = data.get("ex_back")
    if back == "adm:current":
        return "adm:current"
    return f"adm:tpl:{template_id}"


async def _list_current_exercises(
    session, *, crew_id: int | None = None
) -> list[tuple[int, str]]:
    q = (
        select(TemplateExercise, WorkoutTemplate)
        .join(WorkoutTemplate, TemplateExercise.template_id == WorkoutTemplate.id)
        .order_by(WorkoutTemplate.name, TemplateExercise.position, TemplateExercise.id)
    )
    if crew_id is not None:
        q = q.where(WorkoutTemplate.crew_id == crew_id)
    result = await session.execute(q)
    items: list[tuple[int, str]] = []
    for ex, tpl in result.all():
        label = (
            f"{ex.name} · {tpl.name} "
            f"({ex.target_sets}×{ex.target_reps_min}-{ex.target_reps_max})"
        )
        items.append((ex.id, label))
    return items


def _parse_targets(text: str) -> tuple[int, int, int, float] | None:
    parts = text.replace(",", ".").split()
    try:
        sets = int(parts[0])
        rmin = int(parts[1])
        rmax = int(parts[2]) if len(parts) > 2 else rmin
        step = float(parts[3]) if len(parts) > 3 else 2.5
        if sets < 1 or rmin < 1 or rmax < rmin:
            raise ValueError
        return sets, rmin, rmax, step
    except (ValueError, IndexError):
        return None


async def _reindex_positions(session, template_id: int) -> None:
    result = await session.execute(
        select(TemplateExercise)
        .where(TemplateExercise.template_id == template_id)
        .order_by(TemplateExercise.position, TemplateExercise.id)
    )
    for i, ex in enumerate(result.scalars().all()):
        ex.position = i


async def _shift_exercise_position(session, exercise_id: int, delta: int) -> tuple[bool, str]:
    """Move exercise up (delta=-1) or down (delta=+1) within its template."""
    ex = await session.get(TemplateExercise, exercise_id)
    if not ex:
        return False, "Упражнение удалено"
    result = await session.execute(
        select(TemplateExercise)
        .where(TemplateExercise.template_id == ex.template_id)
        .order_by(TemplateExercise.position, TemplateExercise.id)
    )
    siblings = list(result.scalars().all())
    idx = next((i for i, item in enumerate(siblings) if item.id == ex.id), None)
    if idx is None:
        return False, "Не найдено"
    new_idx = idx + delta
    if new_idx < 0 or new_idx >= len(siblings):
        return False, "Уже крайнее"
    siblings[idx], siblings[new_idx] = siblings[new_idx], siblings[idx]
    for i, item in enumerate(siblings):
        item.position = i
    await session.commit()
    return True, "Ок"


def _template_text(tpl: WorkoutTemplate) -> str:
    lines = [f"{tpl.name} (#{tpl.hashtag})", ""]
    if not tpl.exercises:
        lines.append("Упражнений пока нет.")
    else:
        lines.append("Нажми упражнение — править, сменить порядок (⬆️⬇️), удалить:")
        for ex in tpl.exercises:
            machine = f" · {ex.machine_name}" if ex.machine_name else ""
            lines.append(
                f"{ex.position + 1}. {ex.name}{machine} — "
                f"{ex.target_sets}×{ex.target_reps_min}-{ex.target_reps_max}"
            )
    return "\n".join(lines)


async def _load_template(
    session, tpl_id: int, *, crew_id: int | None = None
) -> WorkoutTemplate | None:
    q = (
        select(WorkoutTemplate)
        .where(WorkoutTemplate.id == tpl_id)
        .options(selectinload(WorkoutTemplate.exercises))
    )
    if crew_id is not None:
        q = q.where(WorkoutTemplate.crew_id == crew_id)
    return (await session.execute(q)).scalar_one_or_none()


async def _templates_for_crew(session, crew_id: int | None) -> list[WorkoutTemplate]:
    """Templates of one crew only. Empty if crew unknown — never leaks others."""
    if crew_id is None:
        return []
    return list(
        (
            await session.execute(
                select(WorkoutTemplate)
                .where(WorkoutTemplate.crew_id == crew_id)
                .order_by(WorkoutTemplate.name)
            )
        )
        .scalars()
        .all()
    )


async def _actor_crew_id(session, actor: User) -> int | None:
    from app.services.crew import fix_active_crew

    await fix_active_crew(session, actor)
    await session.commit()
    return actor.active_crew_id


def _can_touch_archive(actor: User, item: ExerciseArchive) -> bool:
    """Shared archive: superadmin only. Personal «Мои»: owner or superadmin."""
    if item.owner_user_id is None:
        return bool(actor.is_admin)
    return bool(actor.is_admin or item.owner_user_id == actor.id)


def _archive_back(item: ExerciseArchive) -> str:
    return "adm:myex" if item.owner_user_id is not None else "adm:archive"


def _deny_archive_touch(actor: User, item: ExerciseArchive) -> str | None:
    if _can_touch_archive(actor, item):
        return None
    return "Нельзя менять чужое / общий без суперадмина"


def _load_kind(obj) -> str:
    if getattr(obj, "timed", False):
        return "на время"
    if getattr(obj, "bodyweight", False):
        return "свой вес"
    return "внешний вес"


def _exercise_text(ex: TemplateExercise, template_name: str) -> str:
    from app.data.muscle_groups import format_muscles_ru, parse_muscle_groups

    machine = getattr(ex, "machine_name", None) or "—"
    pair = getattr(ex, "superset_pair_key", None) or "—"
    load = _load_kind(ex)
    muscles = format_muscles_ru(parse_muscle_groups(getattr(ex, "muscle_groups", None)))
    unit = " с" if getattr(ex, "timed", False) else ""
    return (
        f"{ex.name}\n"
        f"Шаблон: {template_name}\n"
        f"Тренажёр: {machine}\n"
        f"Мышцы: {muscles}\n"
        f"Суперсет-пара: {pair}\n"
        f"Нагрузка: {load}\n"
        f"Позиция: {ex.position + 1}\n"
        f"Цель: {ex.target_sets}×{ex.target_reps_min}-{ex.target_reps_max}{unit}\n"
        f"Шаг веса: {ex.weight_step:g} кг"
    )


def _admin_chat_intro(status_line: str, *, photo_max_side: int | None = None) -> str:
    photo_line = ""
    try:
        from app.services.machine_card import (
            DEFAULT_AI_PHOTO_MAX_SIDE,
            ai_photo_label,
        )

        side = (
            int(photo_max_side)
            if photo_max_side is not None
            else DEFAULT_AI_PHOTO_MAX_SIDE
        )
        photo_line = (
            f"📷 Фото→карта: <b>{ui.esc(ai_photo_label(side))}</b> "
            "(кнопка «📷 …» меняет размер фото в запрос к ИИ).\n\n"
        )
    except Exception:
        pass
    return (
        f"{ui.b(ui.BTN_ADM_AI_CHAT)}\n{status_line}\n\n"
        "Пиши свободно или жми кнопки — агент смотрит базу и может "
        "форсить голосования, пинговать, переносить.\n\n"
        f"{photo_line}"
        "<i>Каждый ответ — отдельная карточка. "
        "«Очистить историю» сбрасывает прошлые реплики этого чата.</i>"
    )


async def _ai_photo_max_side() -> int:
    try:
        from app.services.machine_card import (
            DEFAULT_AI_PHOTO_MAX_SIDE,
            get_ai_photo_max_side,
        )

        async with SessionLocal() as session:
            return await get_ai_photo_max_side(session)
    except Exception:
        return 800


@router.message(F.text == ui.BTN_ADM_CHAT_MENU)
async def adm_ai_chat_menu(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    user = await _full_admin(
        message.from_user.id, message.from_user.full_name or "Admin"
    )
    if not user:
        await message.answer("Нет доступа.")
        return
    from app.services.agent.admin_chat_kb import admin_chat_home_kb
    from app.services.coach_delivery import format_nn_status_line
    from app.services.nn_client import get_nn_status

    status = await get_nn_status()
    photo_side = await _ai_photo_max_side()
    await state.set_state(AdminSG.ai_chat)
    await state.update_data(admin_chat_last_ts=0, admin_chat_find=False)
    await message.answer(
        _admin_chat_intro(format_nn_status_line(status), photo_max_side=photo_side),
        reply_markup=main_menu(user=user),
    )
    await message.answer(
        "Быстрые запросы:",
        reply_markup=admin_chat_home_kb(photo_max_side=photo_side),
    )


@router.message(Command("admin"))
@router.message(F.text.in_({ui.BTN_ADMIN, ui.BTN_SETTINGS}))
async def admin_home(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    user = await _load_staff(
        message.from_user.id,
        message.from_user.full_name or "Admin",
    )
    if not user:
        await _deny(message)
        return
    await state.clear()
    title = "Админка Gymflex" if user.is_admin else "Настройки"
    await message.answer(
        f"{ui.ICO_ADMIN} {title}:",
        reply_markup=main_menu(user=user),
    )
    await message.answer(
        "Разделы:" if user.is_admin else "Разделы настроек:",
        reply_markup=admin_menu_kb(full=user.is_admin),
    )


@router.callback_query(F.data == "adm:home")
async def adm_home_cb(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    user = await _load_staff(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.services.hidden_status_live import stop_hidden_status_live

    stop_hidden_status_live()
    await state.clear()
    title = "Админка Gymflex" if user.is_admin else "Настройки"
    await safe_edit_text(
        callback.message,
        f"{ui.ICO_ADMIN} <b>{title}</b>",
        reply_markup=admin_menu_kb(full=user.is_admin),
    )
    await callback.answer()


@router.callback_query(F.data == "adm:achat")
@router.callback_query(F.data == "adm:achat:panel")
async def adm_ai_chat_enter(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    user = await _full_admin(
        callback.from_user.id, callback.from_user.full_name or "Admin"
    )
    if not user:
        await callback.answer("Только полный админ", show_alert=True)
        return
    from app.services.agent.admin_chat_kb import admin_chat_home_kb
    from app.services.nn_client import NnStatus, get_nn_status
    from app.services.coach_delivery import format_nn_status_line

    status = await get_nn_status()
    photo_side = await _ai_photo_max_side()
    await state.set_state(AdminSG.ai_chat)
    await state.update_data(admin_chat_last_ts=0, admin_chat_find=False)
    await safe_edit_text(
        callback.message,
        _admin_chat_intro(format_nn_status_line(status), photo_max_side=photo_side),
        reply_markup=admin_chat_home_kb(photo_max_side=photo_side),
    )
    if status != NnStatus.online:
        await callback.answer("NN офлайн — чат может не ответить", show_alert=True)
    else:
        await callback.answer()


@router.callback_query(F.data.regexp(r"^adm:op:(ok|no):\d+$"))
async def adm_op_draft_decide(callback: CallbackQuery, state: FSMContext) -> None:
    """Apply or discard a staged admin-chat mutation draft."""
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _full_admin(
        callback.from_user.id, callback.from_user.full_name or "Admin"
    )
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")
    # adm:op:ok:12
    decide = parts[2]
    draft_id = int(parts[3])
    from app.services.agent.admin_chat_kb import admin_chat_home_kb
    from app.services.agent.admin_ops import apply_draft, discard_draft, get_draft

    text: str | None = None
    async with SessionLocal() as session:
        row = await get_draft(session, draft_id)
        if row is None or int(row.admin_user_id) != int(user.id):
            await callback.answer("Черновик не найден", show_alert=True)
            return
        if row.status != "open":
            await callback.answer(f"Уже «{row.status}»", show_alert=True)
            return
        if decide == "ok":
            result = await apply_draft(
                session,
                row,
                bot=callback.bot,
                origin_chat_id=callback.message.chat.id,
            )
            if not result.get("ok"):
                await callback.answer(
                    (result.get("error") or "Не удалось")[:180],
                    show_alert=True,
                )
                return
            await session.commit()
            if result.get("notice_inplace") and result.get("notice_html"):
                text = (
                    f"{result['notice_html']}\n\n"
                    f"<i>Черновик #{draft_id} выполнен.</i>"
                )
            else:
                sent_note = (
                    "\n<i>В чат тусовки ушло одно уведомление.</i>"
                    if result.get("notice_sent")
                    else ""
                )
                text = (
                    f"{ui.ICO_DONE} {ui.esc(result.get('message') or 'Применено.')}\n\n"
                    f"<i>Черновик #{draft_id} выполнен.</i>{sent_note}"
                )
            await callback.answer("Применено")
        else:
            result = await discard_draft(session, row)
            await session.commit()
            text = (
                f"Черновик #{draft_id} отклонён.\n"
                f"{ui.esc(row.summary or '')}"
            )
            await callback.answer("Отклонено")
    if not text:
        return
    photo_side = await _ai_photo_max_side()
    await state.set_state(AdminSG.ai_chat)
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=admin_chat_home_kb(photo_max_side=photo_side),
    )


@router.callback_query(F.data == "adm:achat:clear")
async def adm_ai_chat_clear(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    user = await _full_admin(
        callback.from_user.id, callback.from_user.full_name or "Admin"
    )
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.services.agent.admin_chat_kb import admin_chat_home_kb
    from app.services.nn_dialog import clear_dialog

    async with SessionLocal() as session:
        deleted = await clear_dialog(session, int(user.id), kind="chat_admin")
    photo_side = await _ai_photo_max_side()
    await state.set_state(AdminSG.ai_chat)
    await state.update_data(admin_chat_last_ts=0, admin_chat_find=False)
    await safe_edit_text(
        callback.message,
        (
            f"{ui.ICO_DONE} История админ-чата очищена"
            f" ({deleted} реплик).\n\n"
            "Следующий ответ начнётся с чистого листа."
        ),
        reply_markup=admin_chat_home_kb(photo_max_side=photo_side),
    )
    await callback.answer("История очищена")


@router.callback_query(F.data == "adm:achat:photo")
async def adm_ai_chat_photo_menu(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    user = await _full_admin(
        callback.from_user.id, callback.from_user.full_name or "Admin"
    )
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.services.agent.admin_chat_kb import admin_chat_photo_kb
    from app.services.machine_card import ai_photo_label

    side = await _ai_photo_max_side()
    await state.set_state(AdminSG.ai_chat)
    await safe_edit_text(
        callback.message,
        (
            f"{ui.b('📷 Качество фото → ИИ')}\n\n"
            f"Сейчас: <b>{ui.esc(ai_photo_label(side))}</b>\n\n"
            "Размер стороны Telegram-фото, которое уходит в распознавание "
            "тренажёра (фото→карта). Больше — точнее, но дороже по квоте Tokenn.\n\n"
            "· <b>Эконом · 512</b> — дешевле\n"
            "· <b>Баланс · 800</b> — по умолчанию\n"
            "· <b>Макс · 1280</b> — полный размер (~дорого)"
        ),
        reply_markup=admin_chat_photo_kb(current=side),
    )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^adm:achat:photo:\d+$"))
async def adm_ai_chat_photo_set(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _full_admin(
        callback.from_user.id, callback.from_user.full_name or "Admin"
    )
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    try:
        n = int(callback.data.rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("?", show_alert=True)
        return
    from app.services.agent.admin_chat_kb import admin_chat_photo_kb
    from app.services.machine_card import ai_photo_label, set_ai_photo_max_side

    async with SessionLocal() as session:
        side = await set_ai_photo_max_side(session, n)
    await state.set_state(AdminSG.ai_chat)
    await safe_edit_text(
        callback.message,
        (
            f"{ui.b('📷 Качество фото → ИИ')}\n\n"
            f"Сейчас: <b>{ui.esc(ai_photo_label(side))}</b>\n\n"
            "Размер стороны Telegram-фото, которое уходит в распознавание "
            "тренажёра (фото→карта). Больше — точнее, но дороже по квоте Tokenn.\n\n"
            "· <b>Эконом · 512</b> — дешевле\n"
            "· <b>Баланс · 800</b> — по умолчанию\n"
            "· <b>Макс · 1280</b> — полный размер (~дорого)"
        ),
        reply_markup=admin_chat_photo_kb(current=side),
    )
    await callback.answer(ai_photo_label(side))


@router.callback_query(F.data == "adm:achat:find")
async def adm_ai_chat_find_ask(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    user = await _full_admin(
        callback.from_user.id, callback.from_user.full_name or "Admin"
    )
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.services.agent.admin_chat_kb import admin_chat_find_kb

    await state.set_state(AdminSG.ai_chat)
    await state.update_data(admin_chat_find=True)
    await safe_edit_text(
        callback.message,
        f"{ui.b('🔎 Найти юзера')}\n\n"
        "Напиши id, telegram_id, код или фрагмент имени — "
        "агент вызовет admin_find_user.",
        reply_markup=admin_chat_find_kb(),
    )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^adm:achat:q:[a-z_]+$"))
async def adm_ai_chat_preset(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _full_admin(
        callback.from_user.id, callback.from_user.full_name or "Admin"
    )
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.services.agent.admin_chat_kb import preset_question
    from app.services.coach_delivery import run_coach_and_reply
    from app.services.nn_client import NnStatus, get_nn_status
    import asyncio

    slug = callback.data.rsplit(":", 1)[-1]
    question = preset_question(slug)
    if not question:
        await callback.answer("Неизвестная кнопка", show_alert=True)
        return
    status = await get_nn_status()
    if status != NnStatus.online:
        await callback.answer("Нейросеть недоступна", show_alert=True)
        return
    await state.set_state(AdminSG.ai_chat)
    await state.update_data(admin_chat_find=False)
    try:
        await callback.answer()
    except Exception:
        pass
    label = slug
    try:
        from app.services.agent.admin_chat_kb import ADMIN_CHAT_PRESETS

        label = ADMIN_CHAT_PRESETS[slug][0]
    except Exception:
        pass
    await callback.message.answer(f"↪️ {label}")
    waiting = await callback.message.answer(f"{ui.ICO_NN} Админ-агент · старт…")
    asyncio.create_task(
        run_coach_and_reply(
            bot=callback.bot,
            chat_id=callback.message.chat.id,
            user_id=int(user.id),
            kind="chat_admin",
            question=question,
            waiting_message=waiting,
        )
    )


@router.message(
    AdminSG.ai_chat,
    F.text,
    ~F.text.in_(
        {
            ui.BTN_WORKOUT,
            ui.BTN_TODAY,
            ui.BTN_HISTORY,
            ui.BTN_PROGRAM,
            ui.BTN_PROFILE,
            ui.BTN_COACH,
            ui.BTN_TENNIS,
            ui.BTN_ADMIN,
            ui.BTN_ADM_CHAT_MENU,
            ui.BTN_SETTINGS,
        }
    ),
)
async def adm_ai_chat_message(message: Message, state: FSMContext) -> None:
    if message.from_user is None or not (message.text or "").strip():
        return
    import asyncio
    import time

    from app.services.coach_delivery import run_coach_and_reply
    from app.services.nn_client import NnStatus, get_nn_status

    text = message.text.strip()
    user = await _full_admin(
        message.from_user.id, message.from_user.full_name or "Admin"
    )
    if not user:
        await state.clear()
        await message.answer("Нет доступа.")
        return

    from app.services.coach_ask import maybe_resume_ask_from_message

    if await maybe_resume_ask_from_message(message, accept_new_question=True) == "stop":
        return

    data = await state.get_data()
    last_ts = float(data.get("admin_chat_last_ts") or 0)
    now = time.monotonic()
    if last_ts and (now - last_ts) < 2.0:
        wait = int(2.0 - (now - last_ts)) + 1
        await message.answer(f"Подожди ещё {wait} с.")
        return

    status = await get_nn_status()
    if status != NnStatus.online:
        from app.services.coach_delivery import format_nn_status_line

        await message.answer(
            f"{format_nn_status_line(status)}\nАдмин-чат недоступен — NN офлайн."
        )
        return

    find_mode = bool(data.get("admin_chat_find"))
    if find_mode:
        question = (
            f"Найди юзера по запросу «{text}» и покажи карточку "
            f"(admin_find_user → admin_get_user)."
        )
        await state.update_data(admin_chat_find=False)
    else:
        question = text

    await state.update_data(admin_chat_last_ts=now)
    waiting = await message.answer(f"{ui.ICO_NN} Админ-агент · старт…")
    asyncio.create_task(
        run_coach_and_reply(
            bot=message.bot,
            chat_id=message.chat.id,
            user_id=int(user.id),
            kind="chat_admin",
            question=question,
            waiting_message=waiting,
        )
    )


@router.callback_query(F.data == "adm:crews")
async def adm_crews(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    async with SessionLocal() as session:
        from app.services.crew import list_crews

        crews = await list_crews(session)
    await safe_edit_text(
        callback.message,
        f"{ui.b(ui.BTN_ADM_CREWS)}\n"
        f"тусовок · <b>{len(crews)}</b>\n"
        "<i>Состав и чаты — по тапу. Пересчёт сверит членство с Telegram.</i>",
        reply_markup=admin_crews_kb(crews),
    )
    await callback.answer()


@router.callback_query(F.data == "adm:crews:sync")
async def adm_crews_sync(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await callback.answer("Считаю…")
    async with SessionLocal() as session:
        from app.services.crew import list_crews, sync_crews

        stats = await sync_crews(session, callback.bot)
        crews = await list_crews(session)
    text = (
        f"{ui.b(ui.BTN_ADM_CREWS)}\n"
        f"тусовок · <b>{len(crews)}</b>\n\n"
        f"чатов · {stats['groups']}\n"
        f"crews создано · {stats['crews_created']}\n"
        f"+членов · {stats['members_added']} · − · {stats['members_removed']}\n"
        f"solo · {stats['solos_created']}"
    )
    await safe_edit_text(callback.message, text, reply_markup=admin_crews_kb(crews))


@router.callback_query(F.data.regexp(r"^adm:crew:\d+$"))
async def adm_crew_detail(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    crew_id = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        from app.services.crew import crew_summary, get_crew

        crew = await get_crew(session, crew_id)
        if not crew:
            await callback.answer("Нет такой тусовки", show_alert=True)
            return
        info = await crew_summary(session, crew)
    kind = "solo" if crew.kind.value == "solo" else "group"
    is_group = kind == "group"
    members = info["members"]
    chats = info["chats"]
    mem_lines = [
        f"· {ui.esc(m.short_code)} — {ui.esc(m.display_name)}" for m in members
    ] or ["· (пусто)"]
    chat_lines = [
        f"· {ui.esc(c.title or str(c.chat_id))}" for c in chats
    ] or ["· (нет чатов)"]
    persona_s = (getattr(crew, "persona_slug", None) or "").strip() or "по умолчанию"
    text = (
        f"{ui.b(ui.esc(crew.name))}\n"
        f"#{crew.id} · {kind}\n"
        + (f"Личность · <code>{ui.esc(persona_s)}</code>\n" if is_group else "")
        + f"\n<b>Состав</b> ({len(members)}):\n"
        + "\n".join(mem_lines)
        + f"\n\n<b>Чаты</b> ({len(chats)}):\n"
        + "\n".join(chat_lines)
    )
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=admin_crew_detail_kb(crew_id, is_group=is_group),
    )
    await callback.answer()


def _crew_detail_text(crew, info, *, note: str | None = None) -> str:
    kind = "solo" if crew.kind.value == "solo" else "group"
    is_group = kind == "group"
    members = info["members"]
    chats = info["chats"]
    mem_lines = [
        f"· {ui.esc(m.short_code)} — {ui.esc(m.display_name)}" for m in members
    ] or ["· (пусто)"]
    chat_lines = [
        f"· {ui.esc(c.title or str(c.chat_id))}" for c in chats
    ] or ["· (нет чатов)"]
    persona_s = (getattr(crew, "persona_slug", None) or "").strip() or "по умолчанию"
    body = (
        f"{ui.b(ui.esc(crew.name))}\n"
        f"#{crew.id} · {kind}\n"
        + (f"Личность · <code>{ui.esc(persona_s)}</code>\n" if is_group else "")
        + f"\n<b>Состав</b> ({len(members)}):\n"
        + "\n".join(mem_lines)
        + f"\n\n<b>Чаты</b> ({len(chats)}):\n"
        + "\n".join(chat_lines)
    )
    if note:
        return note + "\n\n" + body
    return body


async def _crew_move_allowed(callback: CallbackQuery) -> bool:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return False
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return False
    return True


@router.callback_query(F.data.startswith("adm:cmv:"))
async def adm_crew_move(callback: CallbackQuery) -> None:
    """Move a member to another crew or to their solo. No outbound messages."""
    if not await _crew_move_allowed(callback):
        return
    parts = callback.data.split(":")
    # adm:cmv:{crew} | u:{crew}:{user} | c:{crew}:{user}:{token} | ok:...
    if len(parts) < 3 or (not parts[2].isdigit() and parts[2] not in {"u", "c", "ok"}):
        await callback.answer()
        return
    from app.db.models import CrewKind
    from app.services.crew import (
        crew_summary,
        get_crew,
        is_member,
        list_crews,
        list_user_crews,
        move_member,
    )

    async def _solo_name(session, user) -> str:
        solos = [
            c for c in await list_user_crews(session, user.id) if c.kind == CrewKind.solo
        ]
        if solos:
            return solos[0].name
        return f"Solo · {user.short_code or user.display_name}"[:128]

    if parts[2].isdigit():
        crew_id = int(parts[2])
        async with SessionLocal() as session:
            crew = await get_crew(session, crew_id)
            if not crew:
                await callback.answer("Нет такой тусовки", show_alert=True)
                return
            info = await crew_summary(session, crew)
        members = info["members"]
        if not members:
            await callback.answer("В тусовке никого", show_alert=True)
            return
        await safe_edit_text(
            callback.message,
            f"{ui.b(ui.esc(crew.name))}\nКого переместить?",
            reply_markup=admin_crew_move_users_kb(crew_id, members),
        )
        await callback.answer()
        return

    action = parts[2]
    if len(parts) < 5 or not parts[3].isdigit() or not parts[4].isdigit():
        await callback.answer()
        return
    crew_id = int(parts[3])
    user_id = int(parts[4])

    if action == "u":
        async with SessionLocal() as session:
            crew = await get_crew(session, crew_id)
            target = await session.get(User, user_id)
            if not crew or not target or not await is_member(session, crew_id, user_id):
                await callback.answer("Его уже нет в этой тусовке", show_alert=True)
                return
            groups = [
                c
                for c in await list_crews(session)
                if c.kind == CrewKind.group and c.id != crew_id
            ]
            own_solos = [
                c
                for c in await list_user_crews(session, target.id)
                if c.kind == CrewKind.solo
            ]
            show_solo = not any(c.id == crew_id for c in own_solos)
            person = f"{target.short_code} — {target.display_name}"
        if not groups and not show_solo:
            await callback.answer("Некуда перемещать", show_alert=True)
            return
        await safe_edit_text(
            callback.message,
            f"Куда переместить {ui.b(ui.esc(person))}?\n"
            "Программа станет программой выбранной тусовки.",
            reply_markup=admin_crew_move_dest_kb(
                crew_id, user_id, groups, show_solo=show_solo
            ),
        )
        await callback.answer()
        return

    if len(parts) < 6:
        await callback.answer()
        return
    token = parts[5]
    if token != "s" and not token.isdigit():
        await callback.answer()
        return

    if action == "c":
        async with SessionLocal() as session:
            crew = await get_crew(session, crew_id)
            target = await session.get(User, user_id)
            if not crew or not target or not await is_member(session, crew_id, user_id):
                await callback.answer("Его уже нет в этой тусовке", show_alert=True)
                return
            if token == "s":
                dest_name = await _solo_name(session, target)
                if crew.kind == CrewKind.solo:
                    await callback.answer("Уже в solo", show_alert=True)
                    return
            else:
                dest = await get_crew(session, int(token))
                if dest is None or dest.kind != CrewKind.group or dest.id == crew_id:
                    await callback.answer("Некуда перемещать", show_alert=True)
                    return
                dest_name = dest.name
            person = target.display_name
            src_name = crew.name
        await safe_edit_text(
            callback.message,
            f"Переместить {ui.b(ui.esc(person))} "
            f"из {ui.b(ui.esc(src_name))} в {ui.b(ui.esc(dest_name))}?\n"
            "Программа переключится на эту тусовку.",
            reply_markup=admin_crew_move_confirm_kb(crew_id, user_id, token),
        )
        await callback.answer()
        return

    if action != "ok":
        await callback.answer()
        return

    async with SessionLocal() as session:
        crew = await get_crew(session, crew_id)
        target = await session.get(User, user_id)
        if not crew or not target or not await is_member(session, crew_id, user_id):
            await callback.answer("Его уже нет в этой тусовке", show_alert=True)
            return
        person = target.display_name
        try:
            if token == "s":
                dest = await move_member(session, target, crew_id, None)
            else:
                dest = await move_member(session, target, crew_id, int(token))
        except (LookupError, ValueError):
            await callback.answer("Не получилось переместить", show_alert=True)
            return
        await session.flush()
        info = await crew_summary(session, dest)
        note = (
            f"✅ {ui.esc(person)} теперь здесь.\n"
            "Программа — эта тусовка."
        )
        text_out = _crew_detail_text(dest, info, note=note)
        dest_id = dest.id
        dest_group = dest.kind.value != "solo"
        await session.commit()
    await safe_edit_text(
        callback.message,
        text_out,
        reply_markup=admin_crew_detail_kb(dest_id, is_group=dest_group),
    )
    await callback.answer("Переместил")


@router.callback_query(F.data == "adm:ranks:global")
@router.callback_query(F.data.startswith("adm:ranks:global:"))
async def adm_ranks_global(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    tab = "overall"
    page = 0
    if callback.data and callback.data.startswith("adm:ranks:global:"):
        parts = callback.data.split(":")
        # adm:ranks:global:{tab}[:page]
        if len(parts) >= 4:
            tab = parts[3] or "overall"
        if len(parts) >= 5:
            try:
                page = int(parts[4])
            except ValueError:
                page = 0
    async with SessionLocal() as session:
        from app.services.strength_levels import (
            collect_athlete_levels,
            format_ranks_absolute,
            format_ranks_by_exercise,
            format_ranks_overall,
            format_ranks_titles,
            load_std_map,
        )

        athletes = await collect_athlete_levels(session, crew_id=None)
        std_map = await load_std_map(session)
        attend_rows = None
        if tab == "attend":
            from app.services.streaks import collect_attendance_ranks

            attend_rows = await collect_attendance_ranks(session, crew_id=None)
    viewer_id = 0
    pages = 1
    if tab == "ex":
        text, pages = format_ranks_by_exercise(athletes, viewer_id=viewer_id, page=page)
    elif tab == "titles":
        text, pages = format_ranks_titles(athletes, viewer_id=viewer_id, page=page)
    elif tab == "abs":
        text = format_ranks_absolute(athletes, viewer_id=viewer_id)
        page = 0
    elif tab == "attend":
        from app.services.streaks import format_ranks_attendance

        text = format_ranks_attendance(attend_rows or [], viewer_id=viewer_id)
        page = 0
    else:
        text = format_ranks_overall(athletes, viewer_id=viewer_id, std_map=std_map)
        tab = "overall"
        page = 0
    header = f"{ui.b(ui.BTN_ADM_RANKS_GLOBAL)}\nplatform-wide\n\n"
    text = header + text
    if len(text) > 4000:
        text = text[:3990] + "…"
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=admin_ranks_global_kb(tab=tab, page=page, pages=pages),
    )
    await callback.answer()


@router.callback_query(F.data == "adm:templates")
async def adm_templates(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Admin"
        )
        crew_id = await _actor_crew_id(session, user)
        templates = await _templates_for_crew(session, crew_id)
    await callback.message.edit_text(
        f"{ui.b(ui.BTN_ADM_TEMPLATES)}\n"
        "<i>Дни программы активной тусовки — создай или открой шаблон.</i>",
        reply_markup=templates_list_kb(templates),
    )
    await callback.answer()


@router.callback_query(F.data == "adm:tpl:new")
async def adm_tpl_new(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(AdminSG.new_template_name)
    await callback.message.answer("Название шаблона, например «День спины»:")
    await callback.answer()


def _hashtag_from_name(name: str) -> str:
    """«День спины» → деньспины (слова слитно, без #)."""
    words = re.findall(r"[0-9A-Za-zА-Яа-яЁё]+", name)
    tag = "".join(words).lower()
    return (tag or "шаблон")[:64]


@router.message(AdminSG.new_template_name)
async def adm_tpl_name(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    actor = await _admin_user(message.from_user.id, message.from_user.full_name or "Admin")
    if not actor:
        return
    name = (message.text or "").strip()
    if len(name) < 2:
        await message.answer("Слишком короткое название.")
        return
    tag = _hashtag_from_name(name)
    async with SessionLocal() as session:
        from app.services.crew import fix_active_crew

        await fix_active_crew(session, actor)
        tpl = WorkoutTemplate(
            name=name,
            hashtag=tag,
            crew_id=actor.active_crew_id,
        )
        session.add(tpl)
        await session.flush()
        from app.services.rotation import MODE_ROTATION, append_rotation_position, crew_mode

        if await crew_mode(session, actor.active_crew_id) == MODE_ROTATION:
            await append_rotation_position(session, tpl)
        await log_program_change(
            session,
            action="tpl.create",
            actor_user_id=actor.id,
            template_name=tpl.name,
            template_id=tpl.id,
            detail=f"#{tag}",
            crew_id=actor.active_crew_id,
        )
        await session.commit()
        await session.refresh(tpl)
        tpl_id = tpl.id
        back_to_rotation = bool((await state.get_data()).get("rotation_return"))
        if back_to_rotation and actor.active_crew_id is not None:
            text, kb = await _rotation_screen(session, actor.active_crew_id)
        else:
            text, kb = None, None
    await state.clear()
    if text is not None:
        await message.answer(
            f"День «{name}» добавлен в ротацию.\n\n{text}",
            reply_markup=kb,
        )
        return
    await message.answer(
        f"Шаблон «{name}» создан (#{tag}). Добавь упражнения:",
        reply_markup=template_detail_kb(tpl_id),
    )


@router.callback_query(F.data.regexp(r"^adm:tpl:\d+$"))
async def adm_tpl_detail(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        return
    tpl_id = int(parts[2])
    await state.clear()
    async with SessionLocal() as session:
        crew_id = await _actor_crew_id(session, actor)
        tpl = await _load_template(session, tpl_id, crew_id=crew_id)
    if not tpl:
        await callback.answer("Нет такого шаблона в твоей тусовке", show_alert=True)
        return
    await callback.message.edit_text(
        _template_text(tpl),
        reply_markup=template_detail_kb(tpl.id, tpl.exercises),
    )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^adm:tpl:del:\d+$"))
async def adm_tpl_del(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    tpl_id = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        crew_id = await _actor_crew_id(session, actor)
        tpl = await _load_template(session, tpl_id, crew_id=crew_id)
        if not tpl:
            await callback.answer("Нет такого шаблона в твоей тусовке", show_alert=True)
            return
        name = tpl.name
        tag = tpl.hashtag
    await callback.message.edit_text(
        f"Удалить шаблон «{name}» (#{tag})?\n"
        "Упражнения дня и привязка в графике пропадут. Логи тренировок останутся.",
        reply_markup=template_delete_confirm_kb(tpl_id),
    )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^adm:tpl:delok:\d+$"))
async def adm_tpl_delok(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    tpl_id = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        from sqlalchemy import delete as sa_delete

        from app.db.models import ScheduleDay

        crew_id = await _actor_crew_id(session, actor)
        tpl = await _load_template(session, tpl_id, crew_id=crew_id)
        if not tpl:
            await callback.answer("Нет такого шаблона в твоей тусовке", show_alert=True)
            return
        # Explicit: ScheduleDay.template_id is NOT NULL — ORM would fail nullifying
        # without cascade on the relationship.
        await session.execute(
            sa_delete(ScheduleDay).where(ScheduleDay.template_id == tpl.id)
        )
        await log_program_change(
            session,
            action="tpl.delete",
            actor_user_id=actor.id,
            template_name=tpl.name,
            template_id=tpl.id,
            detail=f"#{tpl.hashtag}",
            crew_id=crew_id or tpl.crew_id,
        )
        await session.delete(tpl)
        await session.commit()
        templates = await _templates_for_crew(session, crew_id)
    await callback.message.edit_text(
        "Шаблон удалён. Список:",
        reply_markup=templates_list_kb(templates),
    )
    await callback.answer("Удалено")


@router.callback_query(F.data == "adm:noop")
async def adm_noop(callback: CallbackQuery) -> None:
    await callback.answer()


def _adm_pool_scope(raw: str | None) -> str:
    key = (raw or "archive").strip().lower()
    if key in {"m", "mine", "my", "moi"}:
        return "mine"
    return "archive"


@router.callback_query(F.data.startswith("adm:ex:add:"))
async def adm_ex_add(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    tpl_id = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        crew_id = await _actor_crew_id(session, actor)
        tpl = await _load_template(session, tpl_id, crew_id=crew_id)
        if not tpl:
            await callback.answer("Нет шаблона в твоей тусовке", show_alert=True)
            return
        tpl_name = tpl.name
    await state.update_data(xs_tpl_id=tpl_id, tpl_id=tpl_id)
    await callback.message.edit_text(
        f"➕ {ui.b('Добавить упражнение')}\n"
        f"<i>шаблон «{ui.esc(tpl_name)}»</i>\n\n"
        "Найди через поиск, возьми из «Мои»/архива, сфоткай или заведи новое.\n"
        "✓ уже в шаблоне помечается в списках.",
        reply_markup=admin_ex_add_menu_kb(tpl_id),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:ex:pool:"))
async def adm_ex_pool(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")
    # adm:ex:pool:{tpl}:{m|a}
    tpl_id = int(parts[3])
    scope = _adm_pool_scope(parts[4] if len(parts) > 4 else "a")
    await _open_admin_pool(callback, actor, tpl_id=tpl_id, page=0, scope=scope)
    await state.update_data(xs_tpl_id=tpl_id, tpl_id=tpl_id, pool_scope=scope)


@router.callback_query(F.data.startswith("adm:ex:pick:"))
async def adm_ex_pick_page(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")
    # adm:ex:pick:{tpl}:{page} or adm:ex:pick:{tpl}:{scope}:{page}
    tpl_id = int(parts[3])
    if len(parts) >= 6 and parts[4] in {"m", "a"}:
        scope = _adm_pool_scope(parts[4])
        page = int(parts[5])
    else:
        scope = "archive"
        page = int(parts[4])
    await _open_admin_pool(callback, actor, tpl_id=tpl_id, page=page, scope=scope)


async def _open_admin_pool(
    callback: CallbackQuery,
    actor: User,
    *,
    tpl_id: int,
    page: int,
    scope: str,
) -> None:
    if callback.message is None:
        return
    scope_key = _adm_pool_scope(scope)
    async with SessionLocal() as session:
        crew_id = await _actor_crew_id(session, actor)
        tpl = await _load_template(session, tpl_id, crew_id=crew_id)
        if not tpl:
            await callback.answer("Нет шаблона в твоей тусовке", show_alert=True)
            return
        await sync_catalog(session, viewer_user_id=actor.id, crew_id=crew_id)
        items = await list_pool(
            session, viewer_user_id=actor.id, crew_id=crew_id, scope=scope_key
        )
        in_tpl = {name_key(ex.name) for ex in (tpl.exercises if tpl else [])}
        tpl_name = tpl.name
    scope_label = "Мои упражнения" if scope_key == "mine" else "Архив тусовки"
    await callback.message.edit_text(
        f"📚 {ui.b(scope_label)}\n"
        f"<i>в шаблон «{ui.esc(tpl_name)}» · ✓ уже есть</i>",
        reply_markup=archive_pick_kb(
            tpl_id, items, page, in_template_keys=in_tpl, scope=scope_key
        ),
    )
    await callback.answer()


async def apply_archive_to_template(
    callback: CallbackQuery,
    *,
    actor: User,
    tpl_id: int,
    arch_id: int,
) -> bool:
    """Append archive item to template. Returns True on success."""
    if callback.message is None:
        return False
    async with SessionLocal() as session:
        crew_id = await _actor_crew_id(session, actor)
        tpl_ok = await _load_template(session, tpl_id, crew_id=crew_id)
        if not tpl_ok:
            await callback.answer("Нет шаблона в твоей тусовке", show_alert=True)
            return False
        item = await session.get(ExerciseArchive, arch_id)
        if not item:
            await callback.answer("Нет в архиве", show_alert=True)
            return False
        if item.owner_user_id is not None and not actor.is_admin:
            if item.owner_user_id != actor.id:
                from app.services.crew import crew_member_user_ids

                mates = (
                    await crew_member_user_ids(session, crew_id) if crew_id else set()
                )
                if item.owner_user_id not in mates:
                    await callback.answer("Чужое личное упражнение", show_alert=True)
                    return False
        added, msg = await add_exercise_to_template(
            session,
            tpl_id,
            name=item.name,
            target_sets=item.target_sets,
            target_reps_min=item.target_reps_min,
            target_reps_max=item.target_reps_max,
            weight_step=item.weight_step,
            machine_name=getattr(item, "machine_name", None),
            muscle_groups=getattr(item, "muscle_groups", None),
            superset_pair_key=getattr(item, "superset_pair_key", None),
            bodyweight=bool(getattr(item, "bodyweight", False)),
            timed=bool(getattr(item, "timed", False)),
            archive_owner_id=item.owner_user_id,
        )
        added_name = item.name
        if added is None:
            await callback.answer(msg, show_alert=True)
            return False
        tpl = await session.get(WorkoutTemplate, tpl_id)
        await log_program_change(
            session,
            action="ex.add",
            actor_user_id=actor.id,
            exercise_name=added.name,
            template_name=tpl.name if tpl else None,
            exercise_id=added.id,
            template_id=tpl_id,
            detail=(
                f"{added.target_sets}×{added.target_reps_min}-{added.target_reps_max}"
                f" шаг {added.weight_step:g} (из архива)"
            ),
            crew_id=crew_id,
        )
        await session.commit()
        tpl = await _load_template(session, tpl_id, crew_id=crew_id)
    text = (
        f"Добавлено из архива: {added_name}\n\n{_template_text(tpl)}"
        if tpl
        else f"Добавлено: {added_name}"
    )
    await callback.message.edit_text(
        text,
        reply_markup=template_detail_kb(tpl_id, tpl.exercises if tpl else None),
    )
    await callback.answer("Добавлено")
    return True


@router.callback_query(F.data.startswith("adm:ex:new:"))
async def adm_ex_new(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    if not await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    tpl_id = int(callback.data.split(":")[-1])
    await state.set_state(AdminSG.add_exercise_name)
    await state.update_data(tpl_id=tpl_id)
    await callback.message.answer("Название нового упражнения, например «Верхняя тяга»:")
    await callback.answer()


@router.callback_query(F.data.startswith("adm:ex:from:"))
async def adm_ex_from_archive(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")
    tpl_id = int(parts[3])
    arch_id = int(parts[4])
    await apply_archive_to_template(
        callback, actor=actor, tpl_id=tpl_id, arch_id=arch_id
    )


@router.message(AdminSG.add_exercise_name)
async def adm_ex_name(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _admin_user(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    name = (message.text or "").strip()
    if len(name) < 1:
        await message.answer("Нужно название.")
        return
    await state.update_data(ex_name=name)
    await state.set_state(AdminSG.add_exercise_machine)
    await message.answer(
        "Название тренажёра / оборудования (для ИИ), например «Hammer Strength» "
        "или «канат на блоке».\n"
        "Пропуск: «-» или «нет»"
    )


@router.message(AdminSG.add_exercise_machine)
async def adm_ex_machine(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _admin_user(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    raw = (message.text or "").strip()
    skip = raw.lower() in {"-", "нет", "no", "skip", "пропуск", "—"}
    machine = None if skip or not raw else raw[:128]
    await state.update_data(ex_machine=machine)
    await state.set_state(AdminSG.add_exercise_targets)
    await message.answer(
        "Цели в формате: подходы повторы_мин повторы_макс [шаг_кг]\n"
        "Пример: 4 8 12 2.5\n"
        "Или короче: 3 10 12"
    )


@router.message(AdminSG.add_exercise_targets)
async def adm_ex_targets(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    actor = await _admin_user(message.from_user.id, message.from_user.full_name or "Admin")
    if not actor:
        return
    parsed = _parse_targets(message.text or "")
    if not parsed:
        await message.answer("Формат: 4 8 12 2.5")
        return
    sets, rmin, rmax, step = parsed

    data = await state.get_data()
    tpl_id = data["tpl_id"]
    async with SessionLocal() as session:
        crew_id = await _actor_crew_id(session, actor)
        tpl_ok = await _load_template(session, tpl_id, crew_id=crew_id)
        if not tpl_ok:
            await message.answer("Шаблон не из твоей тусовки.")
            await state.clear()
            return
        archive_owner = None if actor.is_admin else actor.id
        existing_arch = await find_archive_for_name(
            session, data["ex_name"], viewer_user_id=actor.id, crew_id=crew_id
        )
        if existing_arch is not None:
            archive_owner = existing_arch.owner_user_id
        added, msg = await add_exercise_to_template(
            session,
            tpl_id,
            name=data["ex_name"],
            target_sets=sets,
            target_reps_min=rmin,
            target_reps_max=rmax,
            weight_step=step,
            machine_name=data.get("ex_machine"),
            archive_owner_id=archive_owner,
        )
        if added is None:
            await message.answer(msg)
            return
        tpl = await session.get(WorkoutTemplate, tpl_id)
        pool = "общий архив" if archive_owner is None else "мои упражнения"
        await log_program_change(
            session,
            action="ex.add",
            actor_user_id=actor.id,
            exercise_name=added.name,
            template_name=tpl.name if tpl else None,
            exercise_id=added.id,
            template_id=tpl_id,
            detail=f"{sets}×{rmin}-{rmax} шаг {step:g} ({pool})",
            crew_id=crew_id,
        )
        await session.commit()
        tpl = await _load_template(session, tpl_id, crew_id=crew_id)

    await state.clear()
    if not tpl:
        await message.answer(msg)
        return
    lines = [f"Добавлено ({pool}). {tpl.name}:"]
    for item in tpl.exercises:
        machine = f" [{item.machine_name}]" if item.machine_name else ""
        lines.append(
            f"{item.position + 1}. {item.name}{machine} — "
            f"{item.target_sets}×{item.target_reps_min}-{item.target_reps_max}"
        )
    await message.answer("\n".join(lines), reply_markup=template_detail_kb(tpl_id, tpl.exercises))


@router.callback_query(F.data.regexp(r"^adm:ex:(up|dn):\d+$"))
async def adm_ex_reorder(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")
    direction = -1 if parts[2] == "up" else 1
    ex_id = int(parts[3])
    data = await state.get_data()
    back = data.get("ex_back")
    async with SessionLocal() as session:
        ex_before = await session.get(TemplateExercise, ex_id)
        old_pos = ex_before.position if ex_before else None
        ok, msg = await _shift_exercise_position(session, ex_id, direction)
        if not ok:
            await callback.answer(msg, show_alert=True)
            return
        ex = await session.get(TemplateExercise, ex_id)
        if not ex:
            await callback.answer("Удалено", show_alert=True)
            return
        tpl = await _load_template(session, ex.template_id)
        tpl_id = ex.template_id
        await log_program_change(
            session,
            action="ex.reorder",
            actor_user_id=actor.id,
            exercise_name=ex.name,
            template_name=tpl.name if tpl else None,
            exercise_id=ex.id,
            template_id=tpl_id,
            detail=f"поз. {old_pos + 1 if old_pos is not None else '?'}→{ex.position + 1}",
        )
        await session.commit()
        if back == "adm:current":
            kb_back = "adm:current"
        else:
            kb_back = f"adm:tpl:{tpl_id}"
        await callback.message.edit_text(
            _exercise_text(ex, tpl.name if tpl else "?"),
            reply_markup=exercise_edit_kb(ex_id, tpl_id, back=kb_back),
        )
    await callback.answer("Порядок обновлён")


@router.callback_query(F.data.startswith("adm:ex:view:"))
async def adm_ex_view(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    if not await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    data = await state.get_data()
    preserved = data.get("ex_back")
    ex_id = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        ex = await session.get(TemplateExercise, ex_id)
        if not ex:
            await callback.answer("Упражнение удалено", show_alert=True)
            return
        tpl = await session.get(WorkoutTemplate, ex.template_id)
        text = _exercise_text(ex, tpl.name if tpl else "?")
        tpl_id = ex.template_id
    back = preserved if preserved == "adm:current" else f"adm:tpl:{tpl_id}"
    await state.update_data(ex_back=back)
    await callback.message.edit_text(
        text,
        reply_markup=exercise_edit_kb(ex_id, tpl_id, back=back),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:ex:name:"))
async def adm_ex_rename_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    if not await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    ex_id = int(callback.data.split(":")[-1])
    data = await state.get_data()
    await state.set_state(AdminSG.edit_exercise_name)
    await state.update_data(exercise_id=ex_id, ex_back=data.get("ex_back"))
    await callback.message.answer("Новое название упражнения:")
    await callback.answer()


@router.message(AdminSG.edit_exercise_name)
async def adm_ex_rename_save(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    actor = await _admin_user(message.from_user.id, message.from_user.full_name or "Admin")
    if not actor:
        return
    name = (message.text or "").strip()
    if len(name) < 1:
        await message.answer("Нужно название.")
        return
    data = await state.get_data()
    ex_id = int(data["exercise_id"])
    async with SessionLocal() as session:
        ex = await session.get(TemplateExercise, ex_id)
        if not ex:
            await state.clear()
            await message.answer("Упражнение уже удалено.")
            return
        old_name = ex.name
        machine = ex.machine_name
        new_name = " ".join(name.split())[:128]
        crew_id = await _actor_crew_id(session, actor)
        arch = await find_archive_for_name(
            session, old_name, viewer_user_id=actor.id, crew_id=crew_id
        )
        # One prototype per name: rename every template copy, never spawn a new archive row.
        copies = await list_instances_by_name(session, old_name)
        if ex not in copies:
            copies.append(ex)
        for copy in copies:
            copy.name = new_name
        owner = None
        if arch is not None:
            arch = await rename_archive_item(session, arch, new_name)
            owner = arch.owner_user_id
            if machine and not arch.machine_name:
                arch.machine_name = machine
        await session.flush()
        n = await set_machine_for_exercise_name(
            session, new_name, machine, owner_user_id=owner
        )
        tpl = await session.get(WorkoutTemplate, ex.template_id)
        tpl_name = tpl.name if tpl else "?"
        tpl_id = ex.template_id
        await log_program_change(
            session,
            action="ex.rename",
            actor_user_id=actor.id,
            exercise_name=ex.name,
            template_name=tpl_name if tpl else None,
            exercise_id=ex.id,
            template_id=tpl_id,
            detail=f"{old_name} → {ex.name}",
        )
        await session.commit()
        text = _exercise_text(ex, tpl_name)
    back = _ex_back_from_data(data, tpl_id)
    await state.clear()
    await state.update_data(ex_back=back)
    note = ""
    if name_key(old_name) != name_key(name):
        note = f"\nТренажёр синхронизирован для {n} копий под новым именем."
    await message.answer(
        f"Название обновлено.{note}\n\n{text}",
        reply_markup=exercise_edit_kb(ex_id, tpl_id, back=back),
    )


@router.callback_query(F.data.startswith("adm:ex:mach:"))
async def adm_ex_machine_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    if not await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    ex_id = int(callback.data.split(":")[-1])
    data = await state.get_data()
    async with SessionLocal() as session:
        ex = await session.get(TemplateExercise, ex_id)
        current = (ex.machine_name if ex else None) or "—"
        siblings = 0
        if ex:
            siblings = len(await list_instances_by_name(session, ex.name))
    await state.set_state(AdminSG.edit_exercise_machine)
    await state.update_data(exercise_id=ex_id, ex_back=data.get("ex_back"))
    await callback.message.answer(
        f"Тренажёр сейчас: {current}\n"
        f"Это свойство прообраза — обновится во всех днях "
        f"({siblings} копий).\n"
        "Новое название (для ИИ), или «-» / «нет» чтобы очистить:"
    )
    await callback.answer()


@router.message(AdminSG.edit_exercise_machine)
async def adm_ex_machine_save(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    actor = await _admin_user(message.from_user.id, message.from_user.full_name or "Admin")
    if not actor:
        return
    raw = (message.text or "").strip()
    skip = raw.lower() in {"-", "нет", "no", "skip", "пропуск", "—", ""}
    machine = None if skip else raw[:128]
    data = await state.get_data()
    ex_id = int(data["exercise_id"])
    async with SessionLocal() as session:
        ex = await session.get(TemplateExercise, ex_id)
        if not ex:
            await state.clear()
            await message.answer("Упражнение уже удалено.")
            return
        old_machine = ex.machine_name or "—"
        n = await set_machine_for_exercise_name(session, ex.name, machine)
        await session.refresh(ex)
        tpl = await session.get(WorkoutTemplate, ex.template_id)
        tpl_name = tpl.name if tpl else "?"
        tpl_id = ex.template_id
        await log_program_change(
            session,
            action="ex.machine",
            actor_user_id=actor.id,
            exercise_name=ex.name,
            template_name=tpl_name if tpl else None,
            exercise_id=ex.id,
            template_id=tpl_id,
            detail=f"{old_machine} → {machine or '—'}",
        )
        await session.commit()
        text = _exercise_text(ex, tpl_name)
    back = _ex_back_from_data(data, tpl_id)
    await state.clear()
    await state.update_data(ex_back=back)
    await message.answer(
        f"Тренажёр обновлён во всех копиях ({n}).\n\n{text}",
        reply_markup=exercise_edit_kb(ex_id, tpl_id, back=back),
    )


def _muscles_editor_text(name: str, keys: list[str], *, copies: int) -> str:
    from app.data.muscle_groups import format_muscles_ru

    return (
        f"{ui.b(name)}\n"
        f"Мышцы: {format_muscles_ru(keys)}\n"
        f"<i>Первая отмеченная = основная. "
        f"Синхрон на все копии ({copies}).</i>\n"
        "Листай зоны, жми мышцы, потом «Готово»."
    )


async def _render_ex_muscles(
    message,
    *,
    ex_id: int,
    zone_idx: int,
    edit: bool = True,
) -> None:
    from app.data.muscle_groups import parse_muscle_groups

    async with SessionLocal() as session:
        ex = await session.get(TemplateExercise, ex_id)
        if not ex:
            return
        keys = parse_muscle_groups(ex.muscle_groups)
        copies = len(await list_instances_by_name(session, ex.name))
        name = ex.name
    text = _muscles_editor_text(name, keys, copies=copies)
    kb = muscle_groups_kb(
        selected=keys,
        zone_idx=zone_idx,
        callback_prefix=f"adm:ex:mus:{ex_id}",
        back_cb=f"adm:ex:view:{ex_id}",
    )
    if edit:
        await safe_edit_text(message, text, reply_markup=kb)
    else:
        await message.answer(text, reply_markup=kb)


@router.callback_query(F.data.regexp(r"^adm:ex:mus:\d+$"))
async def adm_ex_muscles_open(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    if not await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    ex_id = int(callback.data.split(":")[-1])
    data = await state.get_data()
    await state.update_data(ex_back=data.get("ex_back"), mus_zone=0)
    await _render_ex_muscles(callback.message, ex_id=ex_id, zone_idx=0, edit=True)
    await callback.answer()


@router.callback_query(F.data.regexp(r"^adm:ex:mus:\d+:z:\d+$"))
async def adm_ex_muscles_zone(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    if not await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")
    ex_id = int(parts[3])
    zone_idx = int(parts[5])
    await state.update_data(mus_zone=zone_idx)
    await _render_ex_muscles(callback.message, ex_id=ex_id, zone_idx=zone_idx, edit=True)
    await callback.answer()


@router.callback_query(F.data.regexp(r"^adm:ex:mus:\d+:t:\d+$"))
async def adm_ex_muscles_toggle(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    if not await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.data.muscle_groups import MUSCLE_KEYS, parse_muscle_groups

    parts = callback.data.split(":")
    ex_id = int(parts[3])
    idx = int(parts[5])
    if idx < 0 or idx >= len(MUSCLE_KEYS):
        await callback.answer("?", show_alert=True)
        return
    key = MUSCLE_KEYS[idx]
    data = await state.get_data()
    zone_idx = int(data.get("mus_zone") or 0)
    async with SessionLocal() as session:
        ex = await session.get(TemplateExercise, ex_id)
        if not ex:
            await callback.answer("Удалено", show_alert=True)
            return
        keys = parse_muscle_groups(ex.muscle_groups)
        if key in keys:
            keys = [k for k in keys if k != key]
        else:
            keys = keys + [key]
        n = await set_muscle_groups_for_exercise_name(session, ex.name, keys)
        await session.commit()
    await _render_ex_muscles(callback.message, ex_id=ex_id, zone_idx=zone_idx, edit=True)
    await callback.answer(f"копий: {n}")


@router.callback_query(F.data.regexp(r"^adm:ex:mus:\d+:done$"))
async def adm_ex_muscles_done(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.data.muscle_groups import format_muscles_ru, parse_muscle_groups

    ex_id = int(callback.data.split(":")[3])
    data = await state.get_data()
    async with SessionLocal() as session:
        ex = await session.get(TemplateExercise, ex_id)
        if not ex:
            await callback.answer("Удалено", show_alert=True)
            return
        keys = parse_muscle_groups(ex.muscle_groups)
        tpl = await session.get(WorkoutTemplate, ex.template_id)
        tpl_name = tpl.name if tpl else "?"
        tpl_id = ex.template_id
        await log_program_change(
            session,
            action="ex.muscles",
            actor_user_id=actor.id,
            exercise_name=ex.name,
            template_name=tpl_name if tpl else None,
            exercise_id=ex.id,
            template_id=tpl_id,
            detail=format_muscles_ru(keys),
        )
        await session.commit()
        text = _exercise_text(ex, tpl_name)
    back = _ex_back_from_data(data, tpl_id)
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=exercise_edit_kb(ex_id, tpl_id, back=back),
    )
    await callback.answer("Ок")


@router.callback_query(F.data.startswith("adm:ex:pair:"))
async def adm_ex_pair_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    if not await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    ex_id = int(callback.data.split(":")[-1])
    data = await state.get_data()
    warn = ""
    async with SessionLocal() as session:
        ex = await session.get(TemplateExercise, ex_id)
        current = (ex.superset_pair_key if ex else None) or "—"
        siblings = 0
        if ex:
            siblings = len(await list_instances_by_name(session, ex.name))
            if ex.superset_pair_key:
                same = (
                    await session.execute(
                        select(TemplateExercise).where(
                            TemplateExercise.template_id == ex.template_id,
                            TemplateExercise.superset_pair_key == ex.superset_pair_key,
                        )
                    )
                ).scalars().all()
                if len(same) > 2:
                    warn = (
                        f"\n⚠️ В этом шаблоне уже {len(same)} упражнений "
                        f"с ключом «{ex.superset_pair_key}» (ожидается 2)."
                    )
    await state.set_state(AdminSG.edit_exercise_pair)
    await state.update_data(exercise_id=ex_id, ex_back=data.get("ex_back"))
    await callback.message.answer(
        f"Ключ суперсет-пары сейчас: {current}\n"
        f"Одинаковый ключ у двух упражнений в шаблоне = пара "
        f"(подход A → сразу B → отдых).\n"
        f"Обновится во всех днях ({siblings} копий).{warn}\n"
        "Новый ключ (латиница/цифры), или «-» / «нет» чтобы очистить:"
    )
    await callback.answer()


@router.message(AdminSG.edit_exercise_pair)
async def adm_ex_pair_save(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    actor = await _admin_user(message.from_user.id, message.from_user.full_name or "Admin")
    if not actor:
        return
    raw = (message.text or "").strip()
    skip = raw.lower() in {"-", "нет", "no", "skip", "пропуск", "—", ""}
    pair = None if skip else raw[:64]
    data = await state.get_data()
    ex_id = int(data["exercise_id"])
    async with SessionLocal() as session:
        ex = await session.get(TemplateExercise, ex_id)
        if not ex:
            await state.clear()
            await message.answer("Упражнение уже удалено.")
            return
        old_pair = ex.superset_pair_key or "—"
        n = await set_pair_key_for_exercise_name(session, ex.name, pair)
        await session.refresh(ex)
        tpl = await session.get(WorkoutTemplate, ex.template_id)
        tpl_name = tpl.name if tpl else "?"
        tpl_id = ex.template_id
        await log_program_change(
            session,
            action="ex.pair",
            actor_user_id=actor.id,
            exercise_name=ex.name,
            template_name=tpl_name if tpl else None,
            exercise_id=ex.id,
            template_id=tpl_id,
            detail=f"{old_pair} → {pair or '—'}",
        )
        await session.commit()
        text = _exercise_text(ex, tpl_name)
        extra = ""
        if ex.superset_pair_key:
            same = (
                await session.execute(
                    select(TemplateExercise).where(
                        TemplateExercise.template_id == ex.template_id,
                        TemplateExercise.superset_pair_key == ex.superset_pair_key,
                    )
                )
            ).scalars().all()
            if len(same) == 1:
                extra = "\n\nПока партнёра в этом шаблоне нет — поставь тот же ключ второму упражнению."
            elif len(same) > 2:
                extra = f"\n\n⚠️ В шаблоне {len(same)} упражнений с этим ключом."
    back = _ex_back_from_data(data, tpl_id)
    await state.clear()
    await state.update_data(ex_back=back)
    await message.answer(
        f"Ключ пары обновлён во всех копиях ({n}).{extra}\n\n{text}",
        reply_markup=exercise_edit_kb(ex_id, tpl_id, back=back),
    )


@router.callback_query(F.data.startswith("adm:ex:bw:"))
async def adm_ex_bw_toggle(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    ex_id = int(callback.data.split(":")[-1])
    data = await state.get_data()
    async with SessionLocal() as session:
        ex = await session.get(TemplateExercise, ex_id)
        if not ex:
            await callback.answer("Упражнение удалено", show_alert=True)
            return
        if getattr(ex, "timed", False):
            await callback.answer("Это упражнение на время — подход в секундах", show_alert=True)
            return
        new_bw = not bool(ex.bodyweight)
        n = await set_bodyweight_for_exercise_name(session, ex.name, new_bw)
        await session.refresh(ex)
        tpl = await session.get(WorkoutTemplate, ex.template_id)
        tpl_name = tpl.name if tpl else "?"
        tpl_id = ex.template_id
        await log_program_change(
            session,
            action="ex.bodyweight",
            actor_user_id=actor.id,
            exercise_name=ex.name,
            template_name=tpl_name if tpl else None,
            exercise_id=ex.id,
            template_id=tpl_id,
            detail="свой вес" if new_bw else "внешний вес",
        )
        await session.commit()
        text = _exercise_text(ex, tpl_name)
    back = _ex_back_from_data(data, tpl_id)
    label = "свой вес" if new_bw else "внешний вес"
    await callback.message.edit_text(
        f"Нагрузка: {label} (копий: {n}).\n\n{text}",
        reply_markup=exercise_edit_kb(ex_id, tpl_id, back=back),
    )
    await callback.answer(label)


@router.callback_query(F.data.startswith("adm:ex:timed:"))
async def adm_ex_timed_toggle(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    ex_id = int(callback.data.split(":")[-1])
    data = await state.get_data()
    async with SessionLocal() as session:
        ex = await session.get(TemplateExercise, ex_id)
        if not ex:
            await callback.answer("Упражнение удалено", show_alert=True)
            return
        new_timed = not bool(ex.timed)
        n = await set_timed_for_exercise_name(session, ex.name, new_timed)
        await session.refresh(ex)
        tpl = await session.get(WorkoutTemplate, ex.template_id)
        tpl_name = tpl.name if tpl else "?"
        tpl_id = ex.template_id
        await log_program_change(
            session,
            action="ex.timed",
            actor_user_id=actor.id,
            exercise_name=ex.name,
            template_name=tpl_name if tpl else None,
            exercise_id=ex.id,
            template_id=tpl_id,
            detail="на время" if new_timed else "повторы",
        )
        await session.commit()
        text = _exercise_text(ex, tpl_name)
    back = _ex_back_from_data(data, tpl_id)
    label = "на время" if new_timed else "повторы"
    await callback.message.edit_text(
        f"Тип: {label} (копий: {n}).\n\n{text}",
        reply_markup=exercise_edit_kb(ex_id, tpl_id, back=back),
    )
    await callback.answer(label)


@router.callback_query(F.data.startswith("adm:ex:tgt:"))
async def adm_ex_targets_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    if not await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    ex_id = int(callback.data.split(":")[-1])
    data = await state.get_data()
    await state.set_state(AdminSG.edit_exercise_targets)
    await state.update_data(exercise_id=ex_id, ex_back=data.get("ex_back"))
    await callback.message.answer(
        "Новые цели: подходы повторы_мин повторы_макс [шаг_кг]\n"
        "Пример: 4 8 12 2.5"
    )
    await callback.answer()


@router.message(AdminSG.edit_exercise_targets)
async def adm_ex_targets_save(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    actor = await _admin_user(message.from_user.id, message.from_user.full_name or "Admin")
    if not actor:
        return
    parsed = _parse_targets(message.text or "")
    if not parsed:
        await message.answer("Формат: 4 8 12 2.5")
        return
    sets, rmin, rmax, step = parsed
    data = await state.get_data()
    ex_id = int(data["exercise_id"])
    async with SessionLocal() as session:
        ex = await session.get(TemplateExercise, ex_id)
        if not ex:
            await state.clear()
            await message.answer("Упражнение уже удалено.")
            return
        old = (
            f"{ex.target_sets}×{ex.target_reps_min}-{ex.target_reps_max}"
            f" шаг {ex.weight_step:g}"
        )
        crew_id = await _actor_crew_id(session, actor)
        ex.target_sets = sets
        ex.target_reps_min = rmin
        ex.target_reps_max = rmax
        ex.weight_step = step
        arch = await find_archive_for_name(
            session, ex.name, viewer_user_id=actor.id, crew_id=crew_id
        )
        if arch is not None:
            arch.target_sets = sets
            arch.target_reps_min = rmin
            arch.target_reps_max = rmax
            arch.weight_step = step
        tpl = await session.get(WorkoutTemplate, ex.template_id)
        tpl_name = tpl.name if tpl else "?"
        tpl_id = ex.template_id
        await log_program_change(
            session,
            action="ex.targets",
            actor_user_id=actor.id,
            exercise_name=ex.name,
            template_name=tpl_name if tpl else None,
            exercise_id=ex.id,
            template_id=tpl_id,
            detail=f"{old} → {sets}×{rmin}-{rmax} шаг {step:g}",
        )
        await session.commit()
        text = _exercise_text(ex, tpl_name)
    back = _ex_back_from_data(data, tpl_id)
    await state.clear()
    await state.update_data(ex_back=back)
    await message.answer(
        f"Цели обновлены.\n\n{text}",
        reply_markup=exercise_edit_kb(ex_id, tpl_id, back=back),
    )


@router.callback_query(F.data.startswith("adm:ex:delok:"))
async def adm_ex_delete_ok(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    ex_id = int(callback.data.split(":")[-1])
    data = await state.get_data()
    back = data.get("ex_back")
    async with SessionLocal() as session:
        ex = await session.get(TemplateExercise, ex_id)
        if not ex:
            await callback.answer("Уже удалено")
            return
        tpl_id = ex.template_id
        name = ex.name
        tpl = await session.get(WorkoutTemplate, tpl_id)
        tpl_name = tpl.name if tpl else None
        detail = (
            f"{ex.target_sets}×{ex.target_reps_min}-{ex.target_reps_max}"
            f" шаг {ex.weight_step:g}"
        )
        crew_id = await _actor_crew_id(session, actor)
        arch = await find_archive_for_name(
            session, name, viewer_user_id=actor.id, crew_id=crew_id
        )
        # Keep the exercise findable after removal; create only if no prototype exists anywhere.
        await upsert_archive(
            session,
            name,
            owner_user_id=(
                arch.owner_user_id
                if arch is not None
                else (None if actor.is_admin else actor.id)
            ),
            target_sets=ex.target_sets,
            target_reps_min=ex.target_reps_min,
            target_reps_max=ex.target_reps_max,
            weight_step=ex.weight_step,
            machine_name=ex.machine_name,
            muscle_groups=ex.muscle_groups,
            superset_pair_key=ex.superset_pair_key,
            bodyweight=bool(ex.bodyweight),
            timed=bool(getattr(ex, "timed", False)),
            overwrite_targets=True,
            overwrite_timed=True,
        )
        states = (
            await session.execute(
                select(UserExerciseState).where(UserExerciseState.exercise_id == ex_id)
            )
        ).scalars().all()
        for st in states:
            await session.delete(st)
        await session.delete(ex)
        await session.flush()
        await _reindex_positions(session, tpl_id)
        await log_program_change(
            session,
            action="ex.remove",
            actor_user_id=actor.id,
            exercise_name=name,
            template_name=tpl_name,
            exercise_id=ex_id,
            template_id=tpl_id,
            detail=detail,
        )
        await session.commit()
        if back == "adm:current":
            from app.services.crew import fix_active_crew

            await fix_active_crew(session, actor)
            items = await _list_current_exercises(
                session, crew_id=actor.active_crew_id
            )
            text = f"Удалено: {name}\n\n{ui.BTN_ADM_CURRENT}"
            kb = current_exercises_kb(items)
        else:
            tpl = await _load_template(session, tpl_id)
            text = f"Удалено: {name}\n\n" + (_template_text(tpl) if tpl else "Шаблон не найден.")
            kb = template_detail_kb(tpl_id, tpl.exercises if tpl else None)
    await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer("Удалено")


@router.callback_query(F.data.startswith("adm:ex:del:"))
async def adm_ex_delete_ask(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    if not await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    # Avoid matching adm:ex:delok:
    if ":delok:" in callback.data:
        return
    ex_id = int(callback.data.split(":")[-1])
    data = await state.get_data()
    back = data.get("ex_back")
    async with SessionLocal() as session:
        ex = await session.get(TemplateExercise, ex_id)
        if not ex:
            await callback.answer("Уже удалено", show_alert=True)
            return
        tpl_id = ex.template_id
        name = ex.name
    await callback.message.edit_text(
        ui.confirm_screen(
            title="Удалить упражнение?",
            lines=[
                f"«{ui.esc(name)}»",
                "из текущего шаблона",
            ],
            footer="Логи прошлых тренировок останутся.",
        ),
        reply_markup=exercise_delete_confirm_kb(ex_id, tpl_id, back=back),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:ex:move:"))
async def adm_ex_move_pick(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    ex_id = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        crew_id = await _actor_crew_id(session, actor)
        ex = await session.get(TemplateExercise, ex_id)
        if not ex:
            await callback.answer("Упражнение удалено", show_alert=True)
            return
        tpl = await session.get(WorkoutTemplate, ex.template_id)
        if not tpl or tpl.crew_id != crew_id:
            await callback.answer("Нет доступа к шаблону", show_alert=True)
            return
        templates = await _templates_for_crew(session, crew_id)
        others = [t for t in templates if t.id != ex.template_id]
        current_id = ex.template_id
        name = ex.name
    if not others:
        await callback.answer("Нет другого шаблона. Сначала создай его.", show_alert=True)
        return
    await callback.message.edit_text(
        f"Куда перенести «{name}»?",
        reply_markup=exercise_move_kb(ex_id, others, current_id),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:ex:mvto:"))
async def adm_ex_move_do(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")
    ex_id = int(parts[3])
    dest_id = int(parts[4])
    async with SessionLocal() as session:
        crew_id = await _actor_crew_id(session, actor)
        ex = await session.get(TemplateExercise, ex_id)
        dest = await _load_template(session, dest_id, crew_id=crew_id)
        if not ex or not dest:
            await callback.answer("Не найдено", show_alert=True)
            return
        source = await session.get(WorkoutTemplate, ex.template_id)
        if not source or source.crew_id != crew_id:
            await callback.answer("Нет доступа к шаблону", show_alert=True)
            return
        if ex.template_id == dest_id:
            await callback.answer("Уже в этом шаблоне")
            return
        source_id = ex.template_id
        source_name = source.name if source else "?"
        last = (
            await session.execute(
                select(TemplateExercise)
                .where(TemplateExercise.template_id == dest_id)
                .order_by(TemplateExercise.position.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        ex.template_id = dest_id
        ex.position = (last.position + 1) if last else 0
        await session.flush()
        await _reindex_positions(session, source_id)
        await _reindex_positions(session, dest_id)
        await log_program_change(
            session,
            action="ex.move",
            actor_user_id=actor.id,
            exercise_name=ex.name,
            template_name=dest.name,
            exercise_id=ex.id,
            template_id=dest_id,
            detail=f"{source_name} → {dest.name}",
            crew_id=crew_id,
        )
        await session.commit()
        dest = await _load_template(session, dest_id, crew_id=crew_id)
        ex_name = ex.name
        dest_name = dest.name if dest else "?"
    text = f"«{ex_name}» перенесено в «{dest_name}».\n\n" + (
        _template_text(dest) if dest else ""
    )
    await callback.message.edit_text(
        text,
        reply_markup=template_detail_kb(dest_id, dest.exercises if dest else None),
    )
    await callback.answer("Перенесено")


@router.callback_query(F.data == "adm:archive")
async def adm_archive(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    actor = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Общий архив — только суперадмин", show_alert=True)
        return
    page = 0
    async with SessionLocal() as session:
        items = await list_archive(session)  # shared only
    await callback.message.edit_text(
        f"{ui.b(ui.BTN_ADM_ARCHIVE)}\n"
        "Общий каталог (правит суперадмин).\n"
        "Личные упражнения — в «Мои упражнения».\n"
        "<i>Удаление из шаблона архив не трогает.</i>",
        reply_markup=archive_list_kb(items, page),
    )
    await callback.answer()


@router.callback_query(F.data == "adm:myex")
@router.callback_query(F.data.startswith("adm:myex:p:"))
async def adm_my_exercises(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    page = 0
    if callback.data and callback.data.startswith("adm:myex:p:"):
        try:
            page = int(callback.data.split(":")[-1])
        except ValueError:
            page = 0
    async with SessionLocal() as session:
        items = await list_archive(session, owner_user_id=actor.id)
    await state.update_data(xs_flow="myex", xs_tpl_id=None, tpl_id=None)
    await callback.message.edit_text(
        f"{ui.b(ui.BTN_ADM_MY_EX)}\n"
        "Твой личный пул. Не попадает в общий архив.\n"
        "Участники твоей тусовки видят их при добавлении в шаблон.",
        reply_markup=archive_list_kb(items, page, prefix="adm:myex"),
    )
    await callback.answer()


async def _start_machine_photo(
    callback: CallbackQuery, state: FSMContext, *, tpl_id: int | None
) -> None:
    await state.set_state(AdminSG.machine_photo_wait)
    await state.update_data(
        photo_tpl_id=tpl_id,
        photo_draft=None,
    )
    hint = (
        "Пришли <b>фото тренажёра</b> (одно, без альбома).\n"
        "ИИ соберёт черновик карточки — проверишь и сохранишь."
    )
    if callback.message:
        await callback.message.answer(hint)
    await callback.answer()


@router.callback_query(F.data.startswith("adm:ex:photo:"))
async def adm_ex_photo_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None:
        return
    if not await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    tpl_id = int(callback.data.split(":")[-1])
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        return
    async with SessionLocal() as session:
        crew_id = await _actor_crew_id(session, actor)
        tpl = await _load_template(session, tpl_id, crew_id=crew_id)
        if not tpl:
            await callback.answer("Нет шаблона в твоей тусовке", show_alert=True)
            return
    await _start_machine_photo(callback, state, tpl_id=tpl_id)


@router.callback_query(F.data == "adm:myex:photo")
async def adm_myex_photo_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None:
        return
    if not await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await _start_machine_photo(callback, state, tpl_id=None)


@router.message(AdminSG.machine_photo_wait, F.photo)
async def adm_machine_photo_receive(message: Message, state: FSMContext) -> None:
    if message.from_user is None or not message.photo:
        return
    actor = await _admin_user(message.from_user.id, message.from_user.full_name or "Admin")
    if not actor:
        await message.answer("Нет доступа.")
        await state.clear()
        return

    from io import BytesIO

    from app.services.machine_card import (
        find_card_duplicates,
        format_draft_preview,
        format_duplicate_warning,
        recognize_machine_photo,
        register_sighting,
    )
    from app.services.archive import list_archive_visible

    from app.services.machine_card import get_ai_photo_max_side, pick_ai_photo

    async with SessionLocal() as session:
        photo = pick_ai_photo(
            message.photo, max_side=await get_ai_photo_max_side(session)
        )
    buf = BytesIO()
    await message.bot.download(photo, destination=buf)
    image_bytes = buf.getvalue()
    if not image_bytes:
        await message.answer("Не удалось скачать фото. Пришли ещё раз.")
        return

    async with SessionLocal() as session:
        crew_id = await _actor_crew_id(session, actor)
        visible = await list_archive_visible(
            session, viewer_user_id=actor.id, crew_id=crew_id, prefer_personal=True
        )
        known = [
            {"name": a.name, "machine_name": a.machine_name} for a in visible[:40]
        ]

    wait = await message.answer("Смотрю фото…")
    draft, err = await recognize_machine_photo(
        image_bytes=image_bytes,
        image_mime="image/jpeg",
        user_id=actor.id,
        user_label=actor.display_name,
        known_cards=known,
    )
    try:
        await wait.delete()
    except Exception:
        pass

    if err or not draft:
        await message.answer(
            err or "Не разобрал фото. Пришли другое или создай вручную.",
        )
        return

    data = await state.get_data()
    tpl_id = data.get("photo_tpl_id")

    async with SessionLocal() as session:
        crew_id = await _actor_crew_id(session, actor)
        await register_sighting(
            session,
            draft=draft,
            user_id=actor.id,
            crew_id=crew_id,
        )
        dups = await find_card_duplicates(
            session,
            name=draft.name,
            machine_name=draft.machine_name,
            viewer_user_id=actor.id,
            crew_id=crew_id,
            muscles=draft.muscle_groups,
        )
        await session.commit()
        name_dups = dups.take_existing_candidates()

    warn = format_duplicate_warning(dups)
    text = "Черновик карточки:\n\n" + format_draft_preview(draft)
    if warn:
        text = text + "\n\n" + warn

    await state.set_state(AdminSG.machine_photo_confirm)
    await state.update_data(photo_draft=draft.to_fsm())
    await message.answer(
        text,
        reply_markup=machine_photo_confirm_kb(
            tpl_id=int(tpl_id) if tpl_id is not None else None,
            name_dups=name_dups,
            machine_dup=bool(dups.by_machine or dups.soft_hits) and not name_dups,
        ),
    )


@router.message(AdminSG.machine_photo_wait)
async def adm_machine_photo_need_photo(message: Message) -> None:
    await message.answer("Нужно именно фото тренажёра (не текст). Или /admin чтобы выйти.")


@router.callback_query(AdminSG.machine_photo_confirm, F.data == "adm:photo:cancel")
@router.callback_query(AdminSG.machine_photo_wait, F.data == "adm:photo:cancel")
async def adm_machine_photo_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    data = await state.get_data()
    tpl_id = data.get("photo_tpl_id")
    await state.clear()
    actor = await _admin_user(
        callback.from_user.id, callback.from_user.full_name or "Admin"
    )
    if not actor:
        await callback.message.edit_text("Отменено.")
        await callback.answer()
        return
    async with SessionLocal() as session:
        if tpl_id is not None:
            crew_id = await _actor_crew_id(session, actor)
            tpl = await _load_template(session, int(tpl_id), crew_id=crew_id)
            if tpl:
                await callback.message.edit_text(
                    _template_text(tpl),
                    reply_markup=template_detail_kb(tpl.id, tpl.exercises),
                )
                await callback.answer("Отменено")
                return
        items = await list_archive(session, owner_user_id=actor.id)
    await callback.message.edit_text(
        f"{ui.b(ui.BTN_ADM_MY_EX)}\nОтменено.",
        reply_markup=archive_list_kb(items, 0, prefix="adm:myex"),
    )
    await callback.answer("Отменено")


@router.callback_query(AdminSG.machine_photo_confirm, F.data.startswith("adm:photo:use:"))
async def adm_machine_photo_use_existing(
    callback: CallbackQuery, state: FSMContext
) -> None:
    """Take existing archive row instead of creating a duplicate name."""
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        await state.clear()
        return
    arch_id = int(callback.data.split(":")[-1])
    data = await state.get_data()
    tpl_id = data.get("photo_tpl_id")

    async with SessionLocal() as session:
        crew_id = await _actor_crew_id(session, actor)
        item = await session.get(ExerciseArchive, arch_id)
        if not item:
            await callback.answer("Уже нет в архиве", show_alert=True)
            return
        visible = await list_archive_visible(
            session, viewer_user_id=actor.id, crew_id=crew_id
        )
        if item.id not in {v.id for v in visible}:
            await callback.answer("Нет доступа к этой карточке", show_alert=True)
            return

        if tpl_id is not None:
            tpl_ok = await _load_template(session, int(tpl_id), crew_id=crew_id)
            if not tpl_ok:
                await state.clear()
                await callback.answer("Шаблон не из твоей тусовки", show_alert=True)
                return
            added, msg = await add_exercise_to_template(
                session,
                int(tpl_id),
                name=item.name,
                target_sets=item.target_sets,
                target_reps_min=item.target_reps_min,
                target_reps_max=item.target_reps_max,
                weight_step=item.weight_step,
                machine_name=item.machine_name,
                muscle_groups=item.muscle_groups,
                        bodyweight=bool(item.bodyweight),
                        timed=bool(getattr(item, "timed", False)),
                        # Keep existing pool (shared / owner); don't spawn a parallel personal copy
                        archive_owner_id=item.owner_user_id,
            )
            if added is None:
                await callback.answer(msg, show_alert=True)
                return
            await log_program_change(
                session,
                action="ex.add",
                actor_user_id=actor.id,
                exercise_name=added.name,
                template_name=tpl_ok.name,
                exercise_id=added.id,
                template_id=int(tpl_id),
                detail="из архива (дубль по фото)",
                crew_id=crew_id,
            )
            await session.commit()
            tpl = await _load_template(session, int(tpl_id), crew_id=crew_id)
            await state.clear()
            await callback.message.edit_text(
                f"Взято существующее: {item.name}\n\n"
                + (_template_text(tpl) if tpl else ""),
                reply_markup=template_detail_kb(
                    int(tpl_id), tpl.exercises if tpl else None
                ),
            )
            await callback.answer("Добавлено")
            return

        # myex context — just open / point to existing
        await state.clear()
        pool = "общее" if item.owner_user_id is None else "личное"
        items = await list_archive(session, owner_user_id=actor.id)
        await callback.message.edit_text(
            f"Уже есть ({pool}): <b>{item.name}</b>\n"
            f"Тренажёр: {item.machine_name or '—'}\n"
            "Новую карточку не создавал — открой в списке или в общем архиве.",
            reply_markup=archive_list_kb(items, 0, prefix="adm:myex"),
        )
    await callback.answer("Ок")


@router.callback_query(AdminSG.machine_photo_confirm, F.data == "adm:photo:ok")
async def adm_machine_photo_confirm(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        await state.clear()
        return

    from app.services.machine_card import (
        MachineCardDraft,
        bind_sighting_archive,
        format_draft_preview,
        resolve_existing_on_save,
    )

    data = await state.get_data()
    draft = MachineCardDraft.from_fsm(data.get("photo_draft"))
    tpl_id = data.get("photo_tpl_id")
    if not draft:
        await state.clear()
        await callback.answer("Черновик потерян", show_alert=True)
        return

    # From «Мои» → always personal; from template → shared if superadmin
    if tpl_id is None:
        archive_owner = actor.id
    else:
        archive_owner = None if actor.is_admin else actor.id
    async with SessionLocal() as session:
        crew_id = await _actor_crew_id(session, actor)
        existing_id = await resolve_existing_on_save(
            session,
            draft=draft,
            viewer_user_id=actor.id,
            crew_id=crew_id,
        )
        if existing_id is not None:
            item = await session.get(ExerciseArchive, existing_id)
            if item is not None:
                await bind_sighting_archive(
                    session,
                    user_id=actor.id,
                    name=draft.name,
                    archive_id=item.id,
                    crew_id=crew_id,
                )
                if tpl_id is not None:
                    tpl_ok = await _load_template(session, int(tpl_id), crew_id=crew_id)
                    if not tpl_ok:
                        await state.clear()
                        await callback.answer("Шаблон не из твоей тусовки", show_alert=True)
                        return
                    added, msg = await add_exercise_to_template(
                        session,
                        int(tpl_id),
                        name=item.name,
                        target_sets=item.target_sets,
                        target_reps_min=item.target_reps_min,
                        target_reps_max=item.target_reps_max,
                        weight_step=item.weight_step,
                        machine_name=item.machine_name,
                        muscle_groups=item.muscle_groups,
                        bodyweight=bool(item.bodyweight),
                        timed=bool(getattr(item, "timed", False)),
                        archive_owner_id=item.owner_user_id,
                    )
                    if added is None:
                        await callback.answer(msg, show_alert=True)
                        return
                    await log_program_change(
                        session,
                        action="ex.add",
                        actor_user_id=actor.id,
                        exercise_name=added.name,
                        template_name=tpl_ok.name,
                        exercise_id=added.id,
                        template_id=int(tpl_id),
                        detail="из фото · взято существующее",
                        crew_id=crew_id,
                    )
                    await session.commit()
                    tpl = await _load_template(session, int(tpl_id), crew_id=crew_id)
                    await state.clear()
                    await callback.message.edit_text(
                        f"Уже было в каталоге — взял: {item.name}\n\n"
                        + (_template_text(tpl) if tpl else ""),
                        reply_markup=template_detail_kb(
                            int(tpl_id), tpl.exercises if tpl else None
                        ),
                    )
                    await callback.answer("Взято существующее")
                    return
                await session.commit()
                items = await list_archive(session, owner_user_id=actor.id)
                await state.clear()
                await callback.message.edit_text(
                    f"Уже есть похожее — не создавал копию:\n<b>{item.name}</b>",
                    reply_markup=archive_list_kb(items, 0, prefix="adm:myex"),
                )
                await callback.answer("Уже есть")
                return

        muscles_json = draft.muscle_groups_json()
        if tpl_id is not None:
            tpl_ok = await _load_template(session, int(tpl_id), crew_id=crew_id)
            if not tpl_ok:
                await state.clear()
                await callback.answer("Шаблон не из твоей тусовки", show_alert=True)
                return
            added, msg = await add_exercise_to_template(
                session,
                int(tpl_id),
                name=draft.name,
                target_sets=draft.target_sets,
                target_reps_min=draft.target_reps_min,
                target_reps_max=draft.target_reps_max,
                weight_step=draft.weight_step,
                machine_name=draft.machine_name,
                muscle_groups=muscles_json,
                bodyweight=draft.bodyweight,
                archive_owner_id=archive_owner,
            )
            if added is None:
                await callback.answer(msg, show_alert=True)
                return
            await log_program_change(
                session,
                action="ex.add",
                actor_user_id=actor.id,
                exercise_name=added.name,
                template_name=tpl_ok.name,
                exercise_id=added.id,
                template_id=int(tpl_id),
                detail=(
                    f"{draft.target_sets}×{draft.target_reps_min}-{draft.target_reps_max}"
                    f" шаг {draft.weight_step:g} (из фото)"
                ),
                crew_id=crew_id,
            )
            # Find archive id for binding
            from app.services.archive import find_archive_for_name

            arch = await find_archive_for_name(
                session, draft.name, viewer_user_id=actor.id, crew_id=crew_id
            )
            if arch:
                await bind_sighting_archive(
                    session,
                    user_id=actor.id,
                    name=draft.name,
                    archive_id=arch.id,
                    crew_id=crew_id,
                )
            await session.commit()
            tpl = await _load_template(session, int(tpl_id), crew_id=crew_id)
            await state.clear()
            await callback.message.edit_text(
                f"Сохранено из фото: {draft.name}\n\n"
                + (_template_text(tpl) if tpl else ""),
                reply_markup=template_detail_kb(
                    int(tpl_id), tpl.exercises if tpl else None
                ),
            )
            await callback.answer("Сохранено")
            return

        item = await upsert_archive(
            session,
            draft.name,
            owner_user_id=archive_owner,
            target_sets=draft.target_sets,
            target_reps_min=draft.target_reps_min,
            target_reps_max=draft.target_reps_max,
            weight_step=draft.weight_step,
            machine_name=draft.machine_name,
            muscle_groups=muscles_json,
            bodyweight=draft.bodyweight,
            overwrite_targets=True,
            overwrite_machine=True,
            overwrite_muscle_groups=True,
            overwrite_bodyweight=True,
        )
        if item:
            await bind_sighting_archive(
                session,
                user_id=actor.id,
                name=draft.name,
                archive_id=item.id,
                crew_id=crew_id,
            )
        await session.commit()
        items = await list_archive(session, owner_user_id=actor.id)
        item_id = item.id if item else None
    await state.clear()
    text = "Сохранено в «Мои упражнения»."
    if item_id and not draft.muscle_groups:
        text += "\nУкажи мышцы в карточке."
    elif item_id:
        text += f"\n\n{format_draft_preview(draft)}"
    await callback.message.edit_text(
        text,
        reply_markup=archive_list_kb(items, 0, prefix="adm:myex"),
    )
    await callback.answer("Сохранено")


@router.callback_query(F.data.startswith("adm:arch:p:"))
async def adm_archive_page(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Общий архив — только суперадмин", show_alert=True)
        return
    page = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        items = await list_archive(session)
    await callback.message.edit_reply_markup(reply_markup=archive_list_kb(items, page))
    await callback.answer()


@router.callback_query(F.data.startswith("adm:arch:v:"))
async def adm_archive_view(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    item_id = int(callback.data.split(":")[-1])
    from app.data.muscle_groups import format_muscles_ru, parse_muscle_groups

    async with SessionLocal() as session:
        item = await session.get(ExerciseArchive, item_id)
        if not item:
            await callback.answer("Нет в архиве", show_alert=True)
            return
        # View: shared for all staff; personal if owner / crew mate / superadmin
        if item.owner_user_id is not None and not actor.is_admin:
            if item.owner_user_id != actor.id:
                crew_id = await _actor_crew_id(session, actor)
                from app.services.crew import crew_member_user_ids

                mates = (
                    await crew_member_user_ids(session, crew_id)
                    if crew_id
                    else set()
                )
                if item.owner_user_id not in mates:
                    await callback.answer("Чужое личное упражнение", show_alert=True)
                    return
        used = (
            await session.execute(select(TemplateExercise))
        ).scalars().all()
        used = [ex for ex in used if name_key(ex.name) == item.name_key]
        tpl_ids = {ex.template_id for ex in used}
        names = []
        for tid in tpl_ids:
            tpl = await session.get(WorkoutTemplate, tid)
            if tpl:
                names.append(tpl.name)
        pool = "личное" if item.owner_user_id is not None else "общее"
        text = (
            f"{item.name}\n"
            f"Пул: {pool}\n"
            f"Тренажёр: {item.machine_name or '—'}\n"
            f"Мышцы: {format_muscles_ru(parse_muscle_groups(item.muscle_groups))}\n"
            f"Суперсет-пара: {item.superset_pair_key or '—'}\n"
            f"Нагрузка: {_load_kind(item)}\n"
            f"Цель: {item.target_sets}×{item.target_reps_min}-{item.target_reps_max}, "
            f"шаг {item.weight_step:g} кг\n"
            f"Сейчас в шаблонах: {', '.join(names) if names else 'нигде (только архив)'}"
        )
        item_pk = item.id
        back = _archive_back(item)
        can_edit = _can_touch_archive(actor, item)

    if can_edit:
        kb = archive_item_kb(item_pk, back=back)
    else:
        kb = InlineKeyboardMarkup(inline_keyboard=[[btn("⬅️ Назад", back)]])
    await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer()


async def _render_arch_muscles(
    message,
    *,
    item_id: int,
    zone_idx: int,
    edit: bool = True,
) -> None:
    from app.data.muscle_groups import parse_muscle_groups

    async with SessionLocal() as session:
        item = await session.get(ExerciseArchive, item_id)
        if not item:
            return
        keys = parse_muscle_groups(item.muscle_groups)
        copies = len(await list_instances_by_name(session, item.name))
        name = item.name
    text = _muscles_editor_text(name, keys, copies=copies)
    kb = muscle_groups_kb(
        selected=keys,
        zone_idx=zone_idx,
        callback_prefix=f"adm:arch:mus:{item_id}",
        back_cb=f"adm:arch:v:{item_id}",
    )
    if edit:
        await safe_edit_text(message, text, reply_markup=kb)
    else:
        await message.answer(text, reply_markup=kb)


@router.callback_query(F.data.regexp(r"^adm:arch:mus:\d+$"))
async def adm_arch_muscles_open(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    item_id = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        item = await session.get(ExerciseArchive, item_id)
        if not item:
            await callback.answer("Нет в архиве", show_alert=True)
            return
        deny = _deny_archive_touch(actor, item)
        if deny:
            await callback.answer(deny, show_alert=True)
            return
    await state.update_data(mus_zone=0)
    await _render_arch_muscles(callback.message, item_id=item_id, zone_idx=0, edit=True)
    await callback.answer()


@router.callback_query(F.data.regexp(r"^adm:arch:mus:\d+:z:\d+$"))
async def adm_arch_muscles_zone(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")
    item_id = int(parts[3])
    zone_idx = int(parts[5])
    async with SessionLocal() as session:
        item = await session.get(ExerciseArchive, item_id)
        if not item:
            await callback.answer("Нет в архиве", show_alert=True)
            return
        deny = _deny_archive_touch(actor, item)
        if deny:
            await callback.answer(deny, show_alert=True)
            return
    await state.update_data(mus_zone=zone_idx)
    await _render_arch_muscles(callback.message, item_id=item_id, zone_idx=zone_idx, edit=True)
    await callback.answer()


@router.callback_query(F.data.regexp(r"^adm:arch:mus:\d+:t:\d+$"))
async def adm_arch_muscles_toggle(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.data.muscle_groups import MUSCLE_KEYS, parse_muscle_groups

    parts = callback.data.split(":")
    item_id = int(parts[3])
    idx = int(parts[5])
    if idx < 0 or idx >= len(MUSCLE_KEYS):
        await callback.answer("?", show_alert=True)
        return
    key = MUSCLE_KEYS[idx]
    data = await state.get_data()
    zone_idx = int(data.get("mus_zone") or 0)
    async with SessionLocal() as session:
        item = await session.get(ExerciseArchive, item_id)
        if not item:
            await callback.answer("Удалено", show_alert=True)
            return
        deny = _deny_archive_touch(actor, item)
        if deny:
            await callback.answer(deny, show_alert=True)
            return
        keys = parse_muscle_groups(item.muscle_groups)
        if key in keys:
            keys = [k for k in keys if k != key]
        else:
            keys = keys + [key]
        n = await set_muscle_groups_for_exercise_name(
            session, item.name, keys, owner_user_id=item.owner_user_id
        )
        await session.commit()
    await _render_arch_muscles(callback.message, item_id=item_id, zone_idx=zone_idx, edit=True)
    await callback.answer(f"копий: {n}")


@router.callback_query(F.data.regexp(r"^adm:arch:mus:\d+:done$"))
async def adm_arch_muscles_done(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.data.muscle_groups import format_muscles_ru, parse_muscle_groups

    item_id = int(callback.data.split(":")[3])
    async with SessionLocal() as session:
        item = await session.get(ExerciseArchive, item_id)
        if not item:
            await callback.answer("Удалено", show_alert=True)
            return
        deny = _deny_archive_touch(actor, item)
        if deny:
            await callback.answer(deny, show_alert=True)
            return
        keys = parse_muscle_groups(item.muscle_groups)
        await log_program_change(
            session,
            action="ex.muscles",
            actor_user_id=actor.id,
            exercise_name=item.name,
            detail=format_muscles_ru(keys),
        )
        await session.commit()
        used = (
            await session.execute(select(TemplateExercise))
        ).scalars().all()
        used = [ex for ex in used if name_key(ex.name) == item.name_key]
        tpl_ids = {ex.template_id for ex in used}
        names = []
        for tid in tpl_ids:
            tpl = await session.get(WorkoutTemplate, tid)
            if tpl:
                names.append(tpl.name)
        back = _archive_back(item)
        text = (
            f"{item.name}\n"
            f"Тренажёр: {item.machine_name or '—'}\n"
            f"Мышцы: {format_muscles_ru(keys)}\n"
            f"Суперсет-пара: {item.superset_pair_key or '—'}\n"
            f"Нагрузка: {_load_kind(item)}\n"
            f"Цель: {item.target_sets}×{item.target_reps_min}-{item.target_reps_max}, "
            f"шаг {item.weight_step:g} кг\n"
            f"Сейчас в шаблонах: {', '.join(names) if names else 'нигде (только архив)'}"
        )
    await safe_edit_text(
        callback.message, text, reply_markup=archive_item_kb(item_id, back=back)
    )
    await callback.answer("Ок")


@router.callback_query(F.data.startswith("adm:arch:pair:"))
async def adm_archive_pair_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    item_id = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        item = await session.get(ExerciseArchive, item_id)
        if not item:
            await callback.answer("Нет в архиве", show_alert=True)
            return
        deny = _deny_archive_touch(actor, item)
        if deny:
            await callback.answer(deny, show_alert=True)
            return
        current = item.superset_pair_key or "—"
        name = item.name
    await state.set_state(AdminSG.edit_archive_pair)
    await state.update_data(archive_id=item_id)
    await callback.message.answer(
        f"{name}\nКлюч суперсет-пары сейчас: {current}\n"
        "Новый ключ, или «-» / «нет» чтобы очистить "
        "(проставится и во всех копиях в шаблонах):"
    )
    await callback.answer()


@router.message(AdminSG.edit_archive_pair)
async def adm_archive_pair_save(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    actor = await _admin_user(message.from_user.id, message.from_user.full_name or "Admin")
    if not actor:
        return
    raw = (message.text or "").strip()
    skip = raw.lower() in {"-", "нет", "no", "skip", "пропуск", "—", ""}
    pair = None if skip else raw[:64]
    data = await state.get_data()
    item_id = int(data["archive_id"])
    async with SessionLocal() as session:
        item = await session.get(ExerciseArchive, item_id)
        if not item:
            await state.clear()
            await message.answer("Уже удалено из архива.")
            return
        deny = _deny_archive_touch(actor, item)
        if deny:
            await state.clear()
            await message.answer(deny)
            return
        old_pair = item.superset_pair_key or "—"
        n = await set_pair_key_for_exercise_name(
            session, item.name, pair, owner_user_id=item.owner_user_id
        )
        if n > 0:
            await log_program_change(
                session,
                action="ex.pair",
                actor_user_id=actor.id,
                exercise_name=item.name,
                detail=f"{old_pair} → {pair or '—'} (архив, копий {n})",
            )
        await session.commit()
        await session.refresh(item)
        back = _archive_back(item)
        text = (
            f"{item.name}\n"
            f"Тренажёр: {item.machine_name or '—'}\n"
            f"Суперсет-пара: {item.superset_pair_key or '—'}\n"
            f"Нагрузка: {_load_kind(item)}\n"
            f"Обновлено копий в шаблонах: {n}"
        )
        item_pk = item.id
    await state.clear()
    await message.answer(text, reply_markup=archive_item_kb(item_pk, back=back))


@router.callback_query(F.data.startswith("adm:arch:bw:"))
async def adm_archive_bw_toggle(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    item_id = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        item = await session.get(ExerciseArchive, item_id)
        if not item:
            await callback.answer("Нет в архиве", show_alert=True)
            return
        deny = _deny_archive_touch(actor, item)
        if deny:
            await callback.answer(deny, show_alert=True)
            return
        if getattr(item, "timed", False):
            await callback.answer("Это упражнение на время — подход в секундах", show_alert=True)
            return
        new_bw = not bool(item.bodyweight)
        n = await set_bodyweight_for_exercise_name(
            session, item.name, new_bw, owner_user_id=item.owner_user_id
        )
        if n > 0:
            await log_program_change(
                session,
                action="ex.bodyweight",
                actor_user_id=actor.id,
                exercise_name=item.name,
                detail=(
                    f"{'свой вес' if new_bw else 'внешний вес'} (архив, копий {n})"
                ),
            )
        await session.commit()
        await session.refresh(item)
        back = _archive_back(item)
        text = (
            f"{item.name}\n"
            f"Тренажёр: {item.machine_name or '—'}\n"
            f"Суперсет-пара: {item.superset_pair_key or '—'}\n"
            f"Нагрузка: {_load_kind(item)}\n"
            f"Обновлено копий в шаблонах: {n}"
        )
        item_pk = item.id
    label = "свой вес" if new_bw else "внешний вес"
    await callback.message.edit_text(
        text, reply_markup=archive_item_kb(item_pk, back=back)
    )
    await callback.answer(label)


@router.callback_query(F.data.startswith("adm:arch:timed:"))
async def adm_archive_timed_toggle(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    item_id = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        item = await session.get(ExerciseArchive, item_id)
        if not item:
            await callback.answer("Нет в архиве", show_alert=True)
            return
        deny = _deny_archive_touch(actor, item)
        if deny:
            await callback.answer(deny, show_alert=True)
            return
        new_timed = not bool(item.timed)
        n = await set_timed_for_exercise_name(
            session, item.name, new_timed, owner_user_id=item.owner_user_id
        )
        if n > 0:
            await log_program_change(
                session,
                action="ex.timed",
                actor_user_id=actor.id,
                exercise_name=item.name,
                detail=f"{'на время' if new_timed else 'повторы'} (архив, копий {n})",
            )
        await session.commit()
        await session.refresh(item)
        back = _archive_back(item)
        text = (
            f"{item.name}\n"
            f"Тренажёр: {item.machine_name or '—'}\n"
            f"Суперсет-пара: {item.superset_pair_key or '—'}\n"
            f"Нагрузка: {_load_kind(item)}\n"
            f"Обновлено копий в шаблонах: {n}"
        )
        item_pk = item.id
    label = "на время" if new_timed else "повторы"
    await callback.message.edit_text(
        text, reply_markup=archive_item_kb(item_pk, back=back)
    )
    await callback.answer(label)


@router.callback_query(F.data.startswith("adm:arch:del:"))
async def adm_archive_delete(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    item_id = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        item = await session.get(ExerciseArchive, item_id)
        if not item:
            await callback.answer("Уже нет", show_alert=True)
            return
        if not _can_touch_archive(actor, item):
            await callback.answer("Нельзя удалить чужое / общий без суперадмина", show_alert=True)
            return
        personal = item.owner_user_id is not None
        await session.delete(item)
        await session.commit()
        if personal:
            items = await list_archive(session, owner_user_id=actor.id)
            back_prefix = "adm:myex"
            title = "Удалено из «Мои упражнения»."
        else:
            items = await list_archive(session)
            back_prefix = "adm:arch"
            title = "Удалено из общего архива."
    await callback.message.edit_text(
        f"{title} Шаблоны и логи не трогались.",
        reply_markup=archive_list_kb(items, 0, prefix=back_prefix),
    )
    await callback.answer("Удалено")


async def _schedule_screen(session, crew_id: int | None) -> tuple[str, object]:
    from app.db.models import Crew
    from app.services.rotation import MODE_ROTATION, normalize_mode

    crew = await session.get(Crew, crew_id) if crew_id is not None else None
    mode = normalize_mode(getattr(crew, "schedule_mode", None) if crew else None)
    days = (
        await session.execute(
            select(ScheduleDay)
            .where(ScheduleDay.crew_id == crew_id)
            .options(selectinload(ScheduleDay.template))
        )
    ).scalars().all()
    assignments = {d.weekday: d.template.name for d in days if d.template}
    if mode == MODE_ROTATION:
        text = (
            f"{ui.b(ui.BTN_ADM_SCHEDULE)}\n"
            "Сейчас <b>ротация</b>: тренировка — следующий день круга, "
            "у каждого свой. Дни недели ниже не выбирают шаблон "
            "(они сохраняются, если вернуть режим «по дням недели»).\n"
            "<i>Порядок круга и напоминания — «Ротация дней».</i>"
        )
    else:
        text = (
            f"{ui.b(ui.BTN_ADM_SCHEDULE)}\n"
            "<i>Нажми день — назначить шаблон.</i>"
        )
    return text, schedule_kb(assignments, mode=mode)


async def _rotation_screen(session, crew_id: int) -> tuple[str, object]:
    from app.db.models import Crew
    from app.services.reminders import WEEKDAY_NAMES as _NAMES
    from app.services.rotation import json_from_column, ordered_rotation_templates

    crew = await session.get(Crew, crew_id)
    days = await ordered_rotation_templates(session, crew_id)
    reminder = json_from_column(getattr(crew, "reminder_weekdays", None) if crew else None)
    if reminder is None:
        rem_label = "каждый день"
    elif not reminder:
        rem_label = "выключены"
    else:
        rem_label = ", ".join(_NAMES[d] for d in reminder)
    lines = [
        ui.b("Ротация"),
        "Дни идут по кругу, без привязки к дню недели.",
        "Следующий день у каждого своего: после последней начатой или завершённой тренировки.",
        "Нажми название, чтобы переименовать. Стрелки меняют порядок.",
        "",
        f"Напоминания: {rem_label}.",
        "Галочки — в какие дни недели слать напоминание. Сама тренировка от них не зависит.",
    ]
    if not days:
        lines.append("")
        lines.append("Дней пока нет — добавь первый.")
    active = None if reminder is None else set(reminder)
    return "\n".join(lines), rotation_editor_kb(days, active)


@router.callback_query(F.data == "adm:schedule")
async def adm_schedule(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    async with SessionLocal() as session:
        from app.services.crew import fix_active_crew

        await fix_active_crew(session, actor)
        crew_id = actor.active_crew_id
        text, kb = await _schedule_screen(session, crew_id)
    await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data.regexp(r"^adm:sch:\d+$"))
async def adm_sch_day(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    weekday = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        crew_id = await _actor_crew_id(session, actor)
        templates = await _templates_for_crew(session, crew_id)
    if not templates:
        await callback.answer("Сначала создай шаблон", show_alert=True)
        return
    await callback.message.edit_text(
        f"Шаблон для {WEEKDAY_NAMES[weekday]}:",
        reply_markup=schedule_pick_template_kb(weekday, templates),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:schset:"))
async def adm_sch_set(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    _, _, weekday_s, tpl_s = callback.data.split(":")
    weekday = int(weekday_s)
    tpl_id = int(tpl_s)
    async with SessionLocal() as session:
        crew_id = await _actor_crew_id(session, actor)
        tpl_ok = await _load_template(session, tpl_id, crew_id=crew_id)
        if not tpl_ok:
            await callback.answer("Шаблон не из твоей тусовки", show_alert=True)
            return
        existing = (
            await session.execute(
                select(ScheduleDay).where(
                    ScheduleDay.weekday == weekday,
                    ScheduleDay.crew_id == crew_id,
                )
            )
        ).scalar_one_or_none()
        old_name = "rest"
        if existing:
            old_tpl = await session.get(WorkoutTemplate, existing.template_id)
            old_name = old_tpl.name if old_tpl else f"#{existing.template_id}"
            existing.template_id = tpl_id
        else:
            session.add(
                ScheduleDay(weekday=weekday, template_id=tpl_id, crew_id=crew_id)
            )
        new_tpl = await session.get(WorkoutTemplate, tpl_id)
        new_name = new_tpl.name if new_tpl else f"#{tpl_id}"
        await log_program_change(
            session,
            action="sched.set",
            actor_user_id=actor.id,
            template_name=new_name,
            template_id=tpl_id,
            weekday=weekday,
            detail=f"{WEEKDAY_NAMES[weekday]}: {old_name} → {new_name}",
            crew_id=crew_id,
        )
        await session.commit()
        text, kb = await _schedule_screen(session, crew_id)
    await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer("Ок")


@router.callback_query(F.data.startswith("adm:schclear:"))
async def adm_sch_clear(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    weekday = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        from app.services.crew import fix_active_crew

        await fix_active_crew(session, actor)
        crew_id = actor.active_crew_id
        existing = (
            await session.execute(
                select(ScheduleDay).where(
                    ScheduleDay.weekday == weekday,
                    ScheduleDay.crew_id == crew_id,
                )
            )
        ).scalar_one_or_none()
        if existing:
            old_tpl = await session.get(WorkoutTemplate, existing.template_id)
            old_name = old_tpl.name if old_tpl else f"#{existing.template_id}"
            await log_program_change(
                session,
                action="sched.clear",
                actor_user_id=actor.id,
                template_name=old_name,
                template_id=existing.template_id,
                weekday=weekday,
                detail=f"{WEEKDAY_NAMES[weekday]}: {old_name} → rest",
                crew_id=crew_id,
            )
            await session.delete(existing)
            await session.commit()
        text, kb = await _schedule_screen(session, crew_id)
    await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data == "adm:schmode")
async def adm_schedule_mode_menu(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    async with SessionLocal() as session:
        from app.db.models import Crew
        from app.services.rotation import MODE_LABELS, normalize_mode

        crew_id = await _actor_crew_id(session, actor)
        crew = await session.get(Crew, crew_id) if crew_id else None
        mode = normalize_mode(getattr(crew, "schedule_mode", None) if crew else None)
    await callback.message.edit_text(
        f"{ui.b('Режим расписания')}\n"
        f"Сейчас: <b>{MODE_LABELS[mode]}</b>.\n\n"
        "По дням недели — шаблон зависит от пн–вс, как раньше.\n"
        "Ротация — дни по кругу (A/B или A/B/C). Следующий день у каждого "
        "свой, после его последней начатой или завершённой тренировки. "
        "Дни недели можно оставить только для напоминаний.",
        reply_markup=schedule_mode_kb(mode),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:schmode:"))
async def adm_schedule_mode_set(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    mode = callback.data.rsplit(":", 1)[-1]
    async with SessionLocal() as session:
        from app.db.models import Crew
        from app.services.rotation import MODE_ROTATION, set_schedule_mode

        crew_id = await _actor_crew_id(session, actor)
        crew = await session.get(Crew, crew_id) if crew_id else None
        if crew is None:
            await callback.answer("Нет программы", show_alert=True)
            return
        await set_schedule_mode(session, crew, mode, actor_user_id=actor.id)
        await session.commit()
        if mode == MODE_ROTATION:
            text, kb = await _rotation_screen(session, crew.id)
        else:
            text, kb = await _schedule_screen(session, crew.id)
    await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer("Режим обновлён")


@router.callback_query(F.data == "adm:rot")
async def adm_rotation_open(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    async with SessionLocal() as session:
        crew_id = await _actor_crew_id(session, actor)
        if crew_id is None:
            await callback.answer("Нет программы", show_alert=True)
            return
        text, kb = await _rotation_screen(session, crew_id)
    await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data.startswith("adm:rot:"))
async def adm_rotation_action(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    actor = await _admin_user(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")
    # adm:rot:<action>[:id]
    action = parts[2] if len(parts) > 2 else ""
    async with SessionLocal() as session:
        from app.db.models import Crew
        from app.services.rotation import (
            json_from_column,
            move_rotation_day,
            ordered_rotation_templates,
        )

        crew_id = await _actor_crew_id(session, actor)
        crew = await session.get(Crew, crew_id) if crew_id else None
        if crew is None:
            await callback.answer("Нет программы", show_alert=True)
            return
        if action == "add":
            await state.set_state(AdminSG.new_template_name)
            await state.update_data(rotation_return=True)
            await callback.message.answer("Название дня ротации, например «Fullbody A»:")
            await callback.answer()
            return
        if action == "ren" and len(parts) > 3 and parts[3].isdigit():
            tpl_id = int(parts[3])
            days = await ordered_rotation_templates(session, crew.id)
            tpl = next((t for t in days if t.id == tpl_id), None)
            if tpl is None:
                await callback.answer("Нет такого дня", show_alert=True)
                return
            await state.set_state(AdminSG.rotation_day_name)
            await state.update_data(rotation_tpl_id=tpl_id)
            await callback.message.answer(f"Новое название для «{tpl.name}»:")
            await callback.answer()
            return
        if action in {"up", "dn"} and len(parts) > 3 and parts[3].isdigit():
            err = await move_rotation_day(
                session, crew.id, int(parts[3]), -1 if action == "up" else 1
            )
            if err:
                await callback.answer(err, show_alert=True)
                return
            await session.commit()
        elif action == "rem":
            arg = parts[3] if len(parts) > 3 else ""
            if arg == "all":
                crew.reminder_weekdays = None
            elif arg == "none":
                crew.reminder_weekdays = ""
            elif arg.isdigit():
                wd = int(arg)
                current = json_from_column(crew.reminder_weekdays)
                selected = set(range(7)) if current is None else set(current)
                if wd in selected:
                    selected.discard(wd)
                else:
                    selected.add(wd)
                if len(selected) == 7:
                    crew.reminder_weekdays = None
                elif not selected:
                    crew.reminder_weekdays = ""
                else:
                    crew.reminder_weekdays = ",".join(str(d) for d in sorted(selected))
            await session.commit()
        text, kb = await _rotation_screen(session, crew.id)
    await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer()


@router.message(AdminSG.rotation_day_name)
async def adm_rotation_rename(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    actor = await _admin_user(message.from_user.id, message.from_user.full_name or "Admin")
    if not actor:
        return
    name = (message.text or "").strip()
    if len(name) < 2:
        await message.answer("Слишком короткое название.")
        return
    data = await state.get_data()
    tpl_id = data.get("rotation_tpl_id")
    async with SessionLocal() as session:
        crew_id = await _actor_crew_id(session, actor)
        tpl = await _load_template(session, int(tpl_id or 0), crew_id=crew_id)
        if tpl is None or crew_id is None:
            await state.clear()
            await message.answer("День не найден.")
            return
        old = tpl.name
        tpl.name = name[:128]
        tpl.hashtag = _hashtag_from_name(name)
        await log_program_change(
            session,
            action="tpl.rename",
            actor_user_id=actor.id,
            template_name=tpl.name,
            template_id=tpl.id,
            detail=f"{old} → {tpl.name}",
            crew_id=crew_id,
        )
        await session.commit()
        text, kb = await _rotation_screen(session, crew_id)
    await state.clear()
    await message.answer(f"День теперь «{name}».\n\n{text}", reply_markup=kb)


@router.callback_query(F.data == "adm:hours")
async def adm_hours(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await _render_hours(callback.message, state, edit=True)
    await callback.answer()


async def _render_hours(message, state: FSMContext, *, edit: bool = True) -> None:
    settings = get_settings()
    async with SessionLocal() as session:
        group = (await session.execute(select(GroupChat).limit(1))).scalar_one_or_none()
    rec = group.recap_hour if group else settings.recap_hour
    rem = group.reminder_hour if group else settings.reminder_hour
    morning_on = bool(getattr(group, "morning_reminder_enabled", False)) if group else False
    nudge_on = bool(getattr(group, "missing_nudge_enabled", True)) if group else True
    nudge_h = (
        group.missing_nudge_hour
        if group and group.missing_nudge_hour is not None
        else settings.missing_nudge_hour
    )
    wh = (
        group.week_digest_hour
        if group and group.week_digest_hour is not None
        else settings.week_digest_hour
    )
    wd = (
        group.week_digest_weekday
        if group and group.week_digest_weekday is not None
        else settings.week_digest_weekday
    )
    text = (
        f"{ui.b(ui.BTN_ADM_HOURS)}\n\n"
        f"Утро в группу · <b>{'вкл' if morning_on else 'выкл'}</b> · час <b>{rem}:00</b>\n"
        f"<i>По умолчанию выкл — включай кнопкой ниже.</i>\n\n"
        f"Nudge «кто не залогировал» · <b>{'вкл' if nudge_on else 'выкл'}</b> "
        f"· час <b>{nudge_h}:00</b>\n"
        f"Сводка · <b>{rec}:00</b>\n"
        f"Неделя ИИ · <b>{WEEKDAY_NAMES[wd % 7]} {wh}:00</b> "
        f"({ui.esc(settings.timezone)})\n\n"
        "Текст для часов:\n"
        "<code>recap [week_h] [weekday] [morning_h] [nudge_h]</code>\n"
        "пример: <code>22 20 6 8 16</code>"
    )
    kb = admin_hours_kb(morning_on=morning_on, nudge_on=nudge_on)
    if edit:
        await safe_edit_text(message, text, reply_markup=kb)
    else:
        await message.answer(text, reply_markup=kb)


@router.callback_query(F.data == "adm:hours:morning")
async def adm_hours_morning_toggle(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    async with SessionLocal() as session:
        groups = (await session.execute(select(GroupChat))).scalars().all()
        if not groups:
            await callback.answer("Сначала добавь бота в чат", show_alert=True)
            return
        new_val = not bool(getattr(groups[0], "morning_reminder_enabled", False))
        for g in groups:
            g.morning_reminder_enabled = new_val
        await session.commit()
    await _render_hours(callback.message, state, edit=True)
    await callback.answer("Утро " + ("вкл" if new_val else "выкл"))


@router.callback_query(F.data == "adm:hours:nudge")
async def adm_hours_nudge_toggle(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    async with SessionLocal() as session:
        groups = (await session.execute(select(GroupChat))).scalars().all()
        if not groups:
            await callback.answer("Сначала добавь бота в чат", show_alert=True)
            return
        new_val = not bool(getattr(groups[0], "missing_nudge_enabled", True))
        for g in groups:
            g.missing_nudge_enabled = new_val
        await session.commit()
    await _render_hours(callback.message, state, edit=True)
    await callback.answer("Nudge " + ("вкл" if new_val else "выкл"))


@router.callback_query(F.data == "adm:hours:edit")
async def adm_hours_edit(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(AdminSG.set_hours)
    await callback.message.answer(
        "Пришли числа:\n"
        "<code>recap [week_hour] [weekday 0=пн..6=вс] [morning_hour] [nudge_hour]</code>\n"
        "примеры: <code>22</code> · <code>22 20 6</code> · <code>22 20 6 8 16</code>"
    )
    await callback.answer()


@router.message(AdminSG.set_hours)
async def adm_set_hours(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _full_admin(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    parts = (message.text or "").split()
    settings = get_settings()
    try:
        rec = int(parts[0])
        wh = int(parts[1]) if len(parts) >= 2 else settings.week_digest_hour
        wd = int(parts[2]) if len(parts) >= 3 else settings.week_digest_weekday
        rem = int(parts[3]) if len(parts) >= 4 else settings.reminder_hour
        nudge_h = int(parts[4]) if len(parts) >= 5 else settings.missing_nudge_hour
        if not (
            0 <= rec <= 23
            and 0 <= wh <= 23
            and 0 <= wd <= 6
            and 0 <= rem <= 23
            and 0 <= nudge_h <= 23
        ):
            raise ValueError
    except (ValueError, IndexError):
        await message.answer("Формат: 22   или  22 20 6   или  22 20 6 8 16")
        return

    async with SessionLocal() as session:
        groups = (await session.execute(select(GroupChat))).scalars().all()
        if not groups:
            await message.answer(
                "Группа ещё не привязана. Добавь бота в чат — часы сохранятся при появлении группы.\n"
                f"Пока в .env: RECAP_HOUR / WEEK_DIGEST_* / REMINDER_HOUR / MISSING_NUDGE_HOUR."
            )
        for g in groups:
            g.recap_hour = rec
            g.week_digest_hour = wh
            g.week_digest_weekday = wd
            g.reminder_hour = rem
            g.missing_nudge_hour = nudge_h
        await session.commit()
    await state.clear()
    await message.answer(
        f"Часы: сводка {rec}:00, неделя ИИ {WEEKDAY_NAMES[wd]} {wh}:00, "
        f"утро {rem}:00, nudge {nudge_h}:00\n"
        f"<i>Утро всё ещё нужно включить кнопкой в «{ui.BTN_ADM_HOURS}».</i>"
    )


@router.callback_query(F.data.startswith("adm:ret:"))
async def adm_retention(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")
    # adm:ret:7 or adm:ret:7:0 or adm:ret:28:3
    try:
        days = int(parts[2]) if len(parts) > 2 else 7
    except ValueError:
        days = 7
    crew_id: int | None = None
    if len(parts) > 3:
        try:
            raw = int(parts[3])
            crew_id = None if raw == 0 else raw
        except ValueError:
            crew_id = None

    from app.services.crew import list_crews
    from app.services.retention_metrics import (
        compute_retention_metrics,
        format_retention_card_html,
    )

    async with SessionLocal() as session:
        crews = await list_crews(session)
        data = await compute_retention_metrics(session, days=days, crew_id=crew_id)
        text = format_retention_card_html(data)
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=admin_retention_kb(days=days, crew_id=crew_id, crews=crews),
    )
    await callback.answer()


def _backup_stem_path(stem: str):
    from app.services.backup import backups_dir, resolve_backup_zip

    path = resolve_backup_zip(stem)
    if path is not None:
        return path
    return backups_dir() / "__invalid__.zip"


async def _render_backups_home(message, *, edit: bool = True) -> None:
    from app.services.backup import (
        format_backups_home_html,
        get_backup_settings,
        list_backups,
    )

    settings = get_settings()
    async with SessionLocal() as session:
        cfg = await get_backup_settings(session)
    items = list_backups(settings)
    text = format_backups_home_html(
        enabled=cfg.enabled,
        hour=cfg.hour,
        keep_days=cfg.keep_days,
        timezone=settings.timezone,
        last_cron_date=cfg.last_cron_date,
        items=items,
        interval_days=cfg.interval_days,
    )
    kb = admin_backups_kb(enabled=cfg.enabled)
    if edit:
        await safe_edit_text(message, text, reply_markup=kb)
    else:
        await message.answer(text, reply_markup=kb)


@router.callback_query(F.data == "adm:backups")
async def adm_backups(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await _render_backups_home(callback.message, edit=True)
    await callback.answer()


@router.callback_query(F.data == "adm:bak:toggle")
async def adm_bak_toggle(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.services.backup import get_backup_settings, set_backup_enabled

    async with SessionLocal() as session:
        cfg = await get_backup_settings(session)
        cfg = await set_backup_enabled(session, not cfg.enabled)
    await _render_backups_home(callback.message, edit=True)
    await callback.answer("Вкл" if cfg.enabled else "Выкл")


@router.callback_query(F.data == "adm:bak:hour")
async def adm_bak_hour_menu(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await safe_edit_text(
        callback.message,
        f"{ui.b(ui.BTN_ADM_BACKUPS)}\n\nВыбери час авто-бэкапа (каждые 3 дня):",
        reply_markup=admin_backup_hour_kb(),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:bak:h:"))
async def adm_bak_hour_set(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    hour = int(callback.data.split(":")[-1])
    from app.services.backup import set_backup_hour

    async with SessionLocal() as session:
        await set_backup_hour(session, hour)
    await _render_backups_home(callback.message, edit=True)
    await callback.answer(f"{hour:02d}:00")


@router.callback_query(F.data == "adm:bak:hour:ask")
async def adm_bak_hour_ask(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(AdminSG.set_backup_hour)
    await callback.message.answer("Пришли час бэкапа числом 0–23:")
    await callback.answer()


@router.message(AdminSG.set_backup_hour)
async def adm_bak_hour_typed(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _full_admin(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    raw = (message.text or "").strip()
    if not raw.isdigit() or not (0 <= int(raw) <= 23):
        await message.answer("Нужно число 0–23")
        return
    from app.services.backup import set_backup_hour

    async with SessionLocal() as session:
        await set_backup_hour(session, int(raw))
    await state.clear()
    await message.answer(f"Час бэкапа: {int(raw):02d}:00")
    await _render_backups_home(message, edit=False)


@router.callback_query(F.data == "adm:bak:keep")
async def adm_bak_keep_menu(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await safe_edit_text(
        callback.message,
        f"{ui.b(ui.BTN_ADM_BACKUPS)}\n\nСколько дней хранить архивы:",
        reply_markup=admin_backup_keep_kb(),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:bak:k:"))
async def adm_bak_keep_set(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    days = int(callback.data.split(":")[-1])
    from app.services.backup import set_backup_keep_days

    async with SessionLocal() as session:
        await set_backup_keep_days(session, days)
    await _render_backups_home(callback.message, edit=True)
    await callback.answer(f"{days} дн")


@router.callback_query(F.data == "adm:bak:keep:ask")
async def adm_bak_keep_ask(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(AdminSG.set_backup_keep)
    await callback.message.answer("Пришли число дней хранения (1–365):")
    await callback.answer()


@router.message(AdminSG.set_backup_keep)
async def adm_bak_keep_typed(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _full_admin(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    raw = (message.text or "").strip()
    if not raw.isdigit() or not (1 <= int(raw) <= 365):
        await message.answer("Нужно число 1–365")
        return
    from app.services.backup import set_backup_keep_days

    async with SessionLocal() as session:
        await set_backup_keep_days(session, int(raw))
    await state.clear()
    await message.answer(f"Хранить {int(raw)} дн")
    await _render_backups_home(message, edit=False)


@router.callback_query(F.data == "adm:bak:run")
async def adm_bak_run(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await callback.answer("Делаю бэкап…")
    from app.services.backup import format_size, run_backup

    result = await run_backup(trigger="manual")
    if not result.ok or not result.path:
        await callback.message.answer(
            f"❌ Бэкап не удался: {ui.esc(result.error or 'ошибка')}"
        )
        return
    sets = next((d.rows for d in result.datasets if d.name == "workout_log"), 0)
    prune = f"\n🗑 удалено старых: {result.pruned}" if result.pruned else ""
    await callback.message.answer(
        f"✅ Готово\n"
        f"<code>{ui.esc(result.path.name)}</code>\n"
        f"{format_size(result.size)} · {sets} сетов{prune}"
    )
    await _render_backups_home(callback.message, edit=True)


@router.callback_query(F.data.startswith("adm:bak:hist:"))
async def adm_bak_hist(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    page = int(callback.data.split(":")[-1])
    from app.services.backup import format_backup_hist_entry, list_backups

    items = list_backups()
    lines = [f"{ui.b(ui.BTN_ADM_BACKUPS)} · архивы", ""]
    start = page * 8
    chunk = items[start : start + 8]
    if not chunk:
        lines.append("<i>Пока нет архивов.</i>")
    else:
        lines.append(f"стр. <b>{page + 1}</b> · всего <b>{len(items)}</b>")
        lines.append("")
        for info in chunk:
            lines.append(format_backup_hist_entry(info))
            lines.append("")
        while lines and lines[-1] == "":
            lines.pop()
    await safe_edit_text(
        callback.message,
        "\n".join(lines),
        reply_markup=admin_backup_history_kb(items, page=page),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:bak:view:"))
async def adm_bak_view(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    stem = callback.data.split(":")[-1]
    path = _backup_stem_path(stem)
    from app.services.backup import format_backup_detail_html, read_manifest

    if not path.exists():
        await callback.answer("Файл не найден", show_alert=True)
        return
    man = read_manifest(path) or {}
    await safe_edit_text(
        callback.message,
        format_backup_detail_html(path, man),
        reply_markup=admin_backup_detail_kb(stem),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:bak:dl:"))
async def adm_bak_dl(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    stem = callback.data.split(":")[-1]
    from aiogram.types import FSInputFile

    from app.services.backup import (
        TELEGRAM_BOT_UPLOAD_LIMIT,
        format_backup_download_caption,
        format_size,
        read_manifest,
        resolve_backup_zip,
    )

    path = resolve_backup_zip(stem)
    if path is None or not path.is_file():
        await callback.answer("Файл не найден", show_alert=True)
        return
    size = path.stat().st_size
    if size > TELEGRAM_BOT_UPLOAD_LIMIT:
        await callback.answer(
            f"Архив слишком большой для Telegram ({format_size(size)}, лимит 50 МБ).",
            show_alert=True,
        )
        return
    await callback.answer("Отправляю…")
    caption = format_backup_download_caption(path, read_manifest(path) or {})
    try:
        await callback.message.answer_document(
            document=FSInputFile(path),
            caption=caption,
        )
    except Exception as exc:
        await callback.message.answer(
            f"❌ Не удалось отправить архив: {ui.esc(str(exc)[:300])}"
        )


@router.callback_query(F.data.startswith("adm:bak:del:"))
async def adm_bak_del(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    stem = callback.data.split(":")[-1]
    path = _backup_stem_path(stem)
    from app.services.backup import delete_backup, list_backups

    ok = delete_backup(path)
    await callback.answer("Удалено" if ok else "Не удалось", show_alert=not ok)
    from app.services.backup import format_backup_hist_entry

    items = list_backups()
    lines = [f"{ui.b(ui.BTN_ADM_BACKUPS)} · архивы", ""]
    if not items:
        lines.append("<i>Пока нет архивов.</i>")
    else:
        lines.append(f"всего · <b>{len(items)}</b>")
        lines.append("")
        for info in items[:8]:
            lines.append(format_backup_hist_entry(info))
            lines.append("")
        while lines and lines[-1] == "":
            lines.pop()
    await safe_edit_text(
        callback.message,
        "\n".join(lines),
        reply_markup=admin_backup_history_kb(items, page=0),
    )


@router.callback_query(F.data == "adm:missing")
async def adm_missing_today(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    actor = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    settings = get_settings()
    today = datetime.now(ZoneInfo(settings.timezone)).date()
    weekday = today.weekday()
    async with SessionLocal() as session:
        from app.services.crew import fix_active_crew
        from app.services.history import format_missing_today
        from app.services.reminders import get_template_for_weekday

        await fix_active_crew(session, actor)
        crew_id = actor.active_crew_id
        template = await get_template_for_weekday(session, weekday, crew_id=crew_id)
        text = await format_missing_today(
            session,
            today,
            template.id if template else None,
            crew_id=crew_id,
        )
        full = actor.is_admin
    await callback.message.edit_text(text, reply_markup=admin_menu_kb(full=full))
    await callback.answer()


def _format_level_card(std: ExerciseStrengthStandard) -> str:
    unit = "повт." if std.mode == "reps" else "×BW"
    male = thresholds_for(std, "male")
    female = thresholds_for(std, "female")
    labels = " → ".join(LEVEL_LABELS)
    review = " · ⚠️ needs review" if std.needs_review else ""
    male_nums = " · ".join(f"{v:g}" for v in male)
    female_nums = " · ".join(f"{v:g}" for v in female)
    return (
        f"{ui.b(ui.BTN_ADM_LEVELS)}{review}\n\n"
        f"{ui.b(ui.esc(std.name))}\n"
        f"mode · <code>{ui.esc(std.mode)}</code> ({unit})\n"
        f"<i>{labels}</i>\n\n"
        f"<b>М:</b> {male_nums}\n"
        f"<b>Ж:</b> {female_nums}\n\n"
        "<i>Правка: 10 чисел через пробел, строго по возрастанию.</i>"
    )


@router.callback_query(F.data == "adm:levels")
@router.callback_query(F.data.startswith("adm:levels:p:"))
async def adm_levels(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    page = 0
    if callback.data and callback.data.startswith("adm:levels:p:"):
        try:
            page = int(callback.data.split(":")[-1])
        except ValueError:
            page = 0
    async with SessionLocal() as session:
        items = await list_standards(session)
    review_n = sum(1 for s in items if s.needs_review)
    text = (
        f"{ui.b(ui.BTN_ADM_LEVELS)}\n"
        f"эталонов · <b>{len(items)}</b>"
        + (f" · ⚠️ review <b>{review_n}</b>" if review_n else "")
        + "\n×BW = e1RM/вес · R = повторы\n"
        "<i>Выбери упражнение:</i>"
    )
    await callback.message.edit_text(text, reply_markup=admin_levels_kb(items, page=page))
    await callback.answer()


@router.callback_query(F.data == "adm:levels:sync")
async def adm_levels_sync(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    async with SessionLocal() as session:
        added = await sync_standards_from_catalog(session)
        items = await list_standards(session)
    await callback.message.edit_text(
        f"{ui.b(ui.BTN_ADM_LEVELS)}\n"
        f"синхронизация · +<b>{added}</b> новых\n"
        f"всего · <b>{len(items)}</b>",
        reply_markup=admin_levels_kb(items, page=0),
    )
    await callback.answer(f"+{added}")


@router.callback_query(F.data.regexp(r"^adm:lvl:\d+$"))
async def adm_level_detail(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    std_id = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        std = await session.get(ExerciseStrengthStandard, std_id)
    if not std:
        await callback.answer("Не найдено", show_alert=True)
        return
    await callback.message.edit_text(
        _format_level_card(std),
        reply_markup=admin_level_detail_kb(std.id, mode=std.mode),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:lvl:mode:"))
async def adm_level_toggle_mode(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")
    std_id = int(parts[3])
    new_mode = parts[4]
    if new_mode not in {"ratio", "reps"}:
        await callback.answer("Плохой mode", show_alert=True)
        return
    async with SessionLocal() as session:
        std = await session.get(ExerciseStrengthStandard, std_id)
        if not std:
            await callback.answer("Не найдено", show_alert=True)
            return
        std.mode = new_mode
        await session.commit()
        await session.refresh(std)
        card = _format_level_card(std)
        mode = std.mode
        sid = std.id
    await callback.message.edit_text(card, reply_markup=admin_level_detail_kb(sid, mode=mode))
    await callback.answer(f"mode={new_mode}")


@router.callback_query(F.data.startswith("adm:lvl:reset:"))
async def adm_level_reset(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    std_id = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        std = await reset_standard_to_seed(session, std_id)
    if not std:
        await callback.answer("Нет сида для сброса", show_alert=True)
        return
    await callback.message.edit_text(
        _format_level_card(std),
        reply_markup=admin_level_detail_kb(std.id, mode=std.mode),
    )
    await callback.answer("Сброшено")


@router.callback_query(F.data.startswith("adm:lvl:edit:"))
async def adm_level_edit_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")
    std_id = int(parts[3])
    sex = parts[4]
    if sex not in {"male", "female"}:
        await callback.answer("Пол?", show_alert=True)
        return
    async with SessionLocal() as session:
        std = await session.get(ExerciseStrengthStandard, std_id)
    if not std:
        await callback.answer("Не найдено", show_alert=True)
        return
    await state.set_state(AdminSG.edit_level_thresholds)
    await state.update_data(lvl_std_id=std_id, lvl_sex=sex)
    unit = "повт." if std.mode == "reps" else "×BW"
    sex_l = "М" if sex == "male" else "Ж"
    cur = " ".join(f"{v:g}" for v in thresholds_for(std, sex))
    await callback.message.answer(
        f"Пороги <b>{ui.esc(std.name)}</b> ({sex_l}), mode={std.mode}, единицы: {unit}\n"
        f"Сейчас: <code>{ui.esc(cur)}</code>\n\n"
        "Пришли 10 чисел через пробел (Росток→…→Легенда), например:\n"
        "<code>0.28 0.5 0.62 0.75 0.88 1.0 1.25 1.5 1.62 2.06</code>"
    )
    await callback.answer()


@router.message(AdminSG.edit_level_thresholds)
async def adm_level_edit_save(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _full_admin(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    data = await state.get_data()
    std_id = data.get("lvl_std_id")
    sex = data.get("lvl_sex")
    parts = (message.text or "").replace(",", ".").split()
    try:
        values = [float(x) for x in parts]
        if len(values) != 10:
            raise ValueError("need_10")
    except ValueError:
        await message.answer("Нужно ровно 10 чисел через пробел.")
        return
    async with SessionLocal() as session:
        std = await session.get(ExerciseStrengthStandard, int(std_id))
        if not std:
            await state.clear()
            await message.answer("Эталон пропал.")
            return
        try:
            set_thresholds(std, str(sex), values)
        except ValueError as exc:
            if str(exc) == "not_increasing":
                await message.answer("Числа должны строго возрастать.")
                return
            await message.answer("Нужно ровно 10 чисел.")
            return
        await session.commit()
        await session.refresh(std)
        card = _format_level_card(std)
        sid, mode = std.id, std.mode
    await state.clear()
    await message.answer(card, reply_markup=admin_level_detail_kb(sid, mode=mode))


@router.callback_query(F.data == "adm:tasks")
async def adm_tasks_board(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.keyboards import admin_tasks_kb
    from app.services.scheduled_tasks import format_jobs_board, list_today_jobs

    async with SessionLocal() as session:
        jobs = await list_today_jobs(session)
    await safe_edit_text(
        callback.message,
        format_jobs_board(jobs),
        reply_markup=admin_tasks_kb(jobs),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:tasks:v:"))
async def adm_tasks_view(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    kind = callback.data.split(":")[-1]
    from app.keyboards import admin_task_detail_kb
    from app.services.scheduled_tasks import format_job_detail, get_today_job

    async with SessionLocal() as session:
        job = await get_today_job(session, kind)
    if job is None:
        await callback.answer("Неизвестная задача", show_alert=True)
        return
    await safe_edit_text(
        callback.message,
        format_job_detail(job),
        reply_markup=admin_task_detail_kb(job),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:tasks:cancel:"))
async def adm_tasks_cancel(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    kind = callback.data.split(":")[-1]
    from app.keyboards import admin_task_detail_kb
    from app.services.scheduled_tasks import (
        cancel_today,
        format_job_detail,
        get_today_job,
    )

    async with SessionLocal() as session:
        try:
            await cancel_today(session, kind)
        except ValueError:
            await callback.answer("?", show_alert=True)
            return
        job = await get_today_job(session, kind)
    if job is None:
        await callback.answer("Ок")
        return
    await safe_edit_text(
        callback.message,
        format_job_detail(job),
        reply_markup=admin_task_detail_kb(job),
    )
    await callback.answer("Отменено на сегодня")


@router.callback_query(F.data.startswith("adm:tasks:restore:"))
async def adm_tasks_restore(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    kind = callback.data.split(":")[-1]
    from app.keyboards import admin_task_detail_kb
    from app.services.scheduled_tasks import (
        format_job_detail,
        get_today_job,
        restore_today,
    )

    async with SessionLocal() as session:
        try:
            await restore_today(session, kind)
        except ValueError:
            await callback.answer("?", show_alert=True)
            return
        job = await get_today_job(session, kind)
    if job is None:
        await callback.answer("Ок")
        return
    await safe_edit_text(
        callback.message,
        format_job_detail(job),
        reply_markup=admin_task_detail_kb(job),
    )
    await callback.answer("Возвращено")


@router.callback_query(F.data.startswith("adm:tasks:force:"))
async def adm_tasks_force(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    kind = callback.data.split(":")[-1]
    from app.keyboards import admin_task_detail_kb
    from app.services.scheduled_tasks import (
        ALL_KINDS,
        format_job_detail,
        get_today_job,
    )

    if kind not in ALL_KINDS:
        await callback.answer("?", show_alert=True)
        return

    await callback.answer("Запускаю…")
    status = "Готово"

    try:
        if kind == "recap":
            from app.services.broadcast_admin import force_broadcast

            status = await force_broadcast(
                callback.bot,
                kind="rec",
                target_chat_id=callback.from_user.id,
                target_label="моя личка",
                admin_user=user,
            )
        elif kind == "week_digest":
            from app.services.broadcast_admin import force_broadcast

            status = await force_broadcast(
                callback.bot,
                kind="wg",
                target_chat_id=callback.from_user.id,
                target_label="моя личка",
                admin_user=user,
            )
        elif kind == "week_plan":
            from app.services.week_plan import force_week_plan

            status, _ = await force_week_plan(
                callback.bot,
                admin_telegram_id=callback.from_user.id,
            )
        elif kind == "program_review":
            from app.services.program_review import force_program_review

            status, _ = await force_program_review(
                callback.bot,
                admin_telegram_id=callback.from_user.id,
            )
        elif kind == "backup":
            from app.services.backup import format_size, run_backup

            result = await run_backup(trigger="manual")
            if result.ok and result.path:
                status = (
                    f"Бэкап: {result.path.name} · {format_size(result.size)}"
                )
            else:
                status = f"Бэкап не удался: {result.error or 'ошибка'}"
    except Exception as exc:
        status = f"Ошибка: {exc}"[:240]

    async with SessionLocal() as session:
        job = await get_today_job(session, kind)
    if job is None:
        await callback.message.answer(status)
        return
    text = f"{format_job_detail(job)}\n\n{status}"
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=admin_task_detail_kb(job),
    )


@router.callback_query(F.data == "adm:bcast")
async def adm_bcast_menu(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.keyboards import admin_bcast_kb
    from app.services.broadcast_admin import get_test_dm_telegram_id

    async with SessionLocal() as session:
        tid = await get_test_dm_telegram_id(session)
    on = tid is not None and tid == callback.from_user.id
    if on:
        status = "🟢 <b>Divert ВКЛ</b> — cron-рассылки только тебе в личку"
        tip = "(с пометкой [TEST · было бы → …])"
    else:
        status = "⚪ <b>Divert ВЫКЛ</b> — рассылки в обычные чаты"
        tip = "Форс — отправить сейчас, без ожидания часа и dedup."
    await safe_edit_text(
        callback.message,
        f"{ui.b(ui.BTN_ADM_BCAST)}\n\n{status}\n{tip}",
        reply_markup=admin_bcast_kb(test_dm_on=on),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:bcast:tdm:"))
async def adm_bcast_toggle_tdm(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    want_on = callback.data.endswith(":1")
    from app.keyboards import admin_bcast_kb
    from app.services.broadcast_admin import get_test_dm_telegram_id, set_test_dm_telegram_id

    async with SessionLocal() as session:
        await set_test_dm_telegram_id(
            session, callback.from_user.id if want_on else None
        )
        tid = await get_test_dm_telegram_id(session)
    on = tid is not None
    if on:
        status = "🟢 <b>Divert ВКЛ</b> — всё в твою личку для теста"
        tip = "Форс — отправить сейчас в выбранный чат."
    else:
        status = "⚪ <b>Divert ВЫКЛ</b> — обычная доставка"
        tip = "Форс — отправить сейчас в выбранный чат."
    await safe_edit_text(
        callback.message,
        f"{ui.b(ui.BTN_ADM_BCAST)}\n\n{status}\n{tip}",
        reply_markup=admin_bcast_kb(test_dm_on=on),
    )
    await callback.answer("Сохранено")


@router.callback_query(F.data.startswith("adm:bcast:k:"))
async def adm_bcast_pick_kind(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    kind = callback.data.split(":")[-1]
    from app.keyboards import admin_bcast_article_topics_kb, admin_bcast_targets_kb
    from app.services.broadcast_admin import FORCE_KINDS
    from app.services.group_chats import list_known_groups

    if kind not in FORCE_KINDS:
        await callback.answer("?", show_alert=True)
        return
    if kind == "art":
        from app.services.articles import list_topics

        async with SessionLocal() as session:
            topics = await list_topics(session)
        await safe_edit_text(
            callback.message,
            f"{ui.b('Форс')} · {ui.esc(FORCE_KINDS[kind])}\n"
            "<i>Какую тему отправить?</i>",
            reply_markup=admin_bcast_article_topics_kb(topics),
        )
        await callback.answer()
        return
    async with SessionLocal() as session:
        groups = await list_known_groups(session)
    await safe_edit_text(
        callback.message,
        f"{ui.b('Форс')} · {ui.esc(FORCE_KINDS[kind])}\n"
        "<i>Куда отправить?</i>",
        reply_markup=admin_bcast_targets_kb(
            kind,
            admin_telegram_id=callback.from_user.id,
            groups=groups,
        ),
    )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^adm:bcast:art:\d+$"))
async def adm_bcast_art_pick_topic(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    topic_id = int(callback.data.split(":")[-1])
    from app.keyboards import admin_bcast_article_targets_kb
    from app.services.articles import get_topic, topic_schedule_label

    async with SessionLocal() as session:
        topic = await get_topic(session, topic_id)
        if not topic:
            await callback.answer("Нет темы", show_alert=True)
            return
        groups = [
            ln.group_chat
            for ln in (topic.chats or [])
            if ln.group_chat is not None and ln.group_chat.active
        ]
        users = [
            ln.user
            for ln in (topic.users or [])
            if ln.user is not None and ln.user.onboarding_done
        ]
        title = topic.title
        sched = topic_schedule_label(topic)
    await safe_edit_text(
        callback.message,
        f"{ui.b('Форс · статья')}\n{ui.esc(title)} · {ui.esc(sched)}\n\n"
        "<i>Куда отправить?</i>\n"
        "«Мне в личку» — только превью, статус не меняет.",
        reply_markup=admin_bcast_article_targets_kb(topic_id, groups, users),
    )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^adm:bcast:artgo:\d+:(me|all|g\d+|u\d+)$"))
async def adm_bcast_art_go(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")
    topic_id = int(parts[3])
    target = parts[4]
    from app.keyboards import admin_bcast_kb
    from app.services.articles import post_article
    from app.services.broadcast_admin import get_test_dm_telegram_id

    await callback.answer("Шлю…")
    try:
        if target == "me":
            status = await post_article(
                callback.bot,
                topic_id,
                force=True,
                override_chat_id=callback.from_user.id,
                override_label="моя личка",
            )
        elif target == "all":
            status = await post_article(callback.bot, topic_id, force=True)
        elif target.startswith("g"):
            gid = int(target[1:])
            status = await post_article(
                callback.bot, topic_id, force=True, only_group_chat_id=gid
            )
        elif target.startswith("u"):
            uid = int(target[1:])
            status = await post_article(
                callback.bot, topic_id, force=True, only_user_id=uid
            )
        else:
            status = "Неизвестная цель"
    except Exception as exc:
        status = f"Ошибка: {exc}"[:200]

    async with SessionLocal() as session:
        tid = await get_test_dm_telegram_id(session)
    on = tid is not None and tid == callback.from_user.id
    await safe_edit_text(
        callback.message,
        f"{ui.BTN_ADM_BCAST}\n\n{ui.esc(status)}",
        reply_markup=admin_bcast_kb(test_dm_on=on),
    )


@router.callback_query(F.data.startswith("adm:bcast:go:"))
async def adm_bcast_go(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    # adm:bcast:go:{kind}:me | adm:bcast:go:{kind}:g{id}
    parts = callback.data.split(":")
    if len(parts) < 5:
        await callback.answer("Битые данные", show_alert=True)
        return
    kind = parts[3]
    target = parts[4]
    from app.keyboards import admin_bcast_kb
    from app.services.broadcast_admin import (
        FORCE_KINDS,
        force_broadcast,
        get_test_dm_telegram_id,
    )

    if kind not in FORCE_KINDS:
        await callback.answer("?", show_alert=True)
        return

    target_chat_id: int
    target_label: str
    if target == "me":
        target_chat_id = callback.from_user.id
        target_label = "моя личка"
    elif target.startswith("g"):
        try:
            gid = int(target[1:])
        except ValueError:
            await callback.answer("Битый чат", show_alert=True)
            return
        async with SessionLocal() as session:
            group = await session.get(GroupChat, gid)
        if not group:
            await callback.answer("Чат не найден", show_alert=True)
            return
        target_chat_id = group.chat_id
        target_label = group.title or str(group.chat_id)
    else:
        await callback.answer("Неизвестная цель", show_alert=True)
        return

    await callback.answer("Шлю…")
    try:
        status = await force_broadcast(
            callback.bot,
            kind=kind,
            target_chat_id=target_chat_id,
            target_label=target_label,
            admin_user=user,
        )
    except Exception as exc:
        status = f"Ошибка: {exc}"[:200]

    async with SessionLocal() as session:
        tid = await get_test_dm_telegram_id(session)
    on = tid is not None and tid == callback.from_user.id
    await safe_edit_text(
        callback.message,
        f"{ui.BTN_ADM_BCAST}\n\n{status}",
        reply_markup=admin_bcast_kb(test_dm_on=on),
    )


@router.callback_query(F.data == "adm:hidden")
async def adm_hidden_menu(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.services.hidden_status_live import paint_hidden_status
    from app.services.program_review import any_hidden_job_running

    await paint_hidden_status(callback.message, start_live=True)
    toast = "Обновлено"
    if any_hidden_job_running():
        from app.services.program_review import get_program_review_run_status
        from app.services.week_plan import get_week_plan_run_status

        run = get_week_plan_run_status() or get_program_review_run_status() or {}
        if run.get("job") == "program_review" or run.get("phase") in {
            "prepare",
            "llm",
            "save",
        }:
            phase = run.get("phase") or "?"
            toast = f"разбор · {phase}"
        else:
            done = int(run.get("done_athletes") or 0)
            total = int(run.get("total_athletes") or 0)
            cur = run.get("current_code")
            chunk = run.get("chunk")
            chunks = run.get("chunks_total")
            if total:
                toast = f"{done}/{total}"
                if cur:
                    toast += f" · {cur}"
                if chunk and chunks:
                    toast += f" · {chunk}/{chunks}"
            elif cur:
                toast = str(cur)
    await callback.answer(toast)


@router.callback_query(F.data == "adm:hidden:hist")
async def adm_hidden_hist(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.keyboards import admin_hidden_kb
    from app.services.hidden_status_live import stop_hidden_status_live
    from app.services.program_review import (
        any_hidden_job_running,
        load_run_history as load_pr_history,
    )
    from app.services.week_plan import format_hidden_hist_entry, load_run_history

    stop_hidden_status_live()
    async with SessionLocal() as session:
        hist_wp = await load_run_history(session)
        hist_pr = await load_pr_history(session)
    merged = sorted(
        [{**h, "job": h.get("job") or "week_plan"} for h in hist_wp]
        + [{**h, "job": h.get("job") or "program_review"} for h in hist_pr],
        key=lambda x: str(x.get("at") or ""),
        reverse=True,
    )
    lines = [f"{ui.b(ui.BTN_ADM_HIDDEN_AI)} · история", ""]
    if not merged:
        lines.append(
            "<i>Пока пусто — запусти форс или дождись автозапуска с дайджестом.</i>"
        )
    else:
        for h in merged:
            lines.append(format_hidden_hist_entry(h, full=True))
            lines.append("")
        while lines and lines[-1] == "":
            lines.pop()
    from app.services.week_plan import _fit_telegram_html

    text = _fit_telegram_html(lines, limit=3900)
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=admin_hidden_kb(running=any_hidden_job_running()),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:hidden:k:"))
async def adm_hidden_pick(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    kind = callback.data.split(":")[-1]
    from app.keyboards import admin_hidden_program_review_kb, admin_hidden_week_plan_kb
    from app.services.program_review import (
        any_hidden_job_running,
        get_program_review_run_status,
        load_stored_advice,
        load_stored_fingerprint,
    )
    from app.services.week_plan import (
        HIDDEN_JOBS,
        get_week_plan_run_status,
        target_week_start,
    )

    if kind not in HIDDEN_JOBS:
        await callback.answer("?", show_alert=True)
        return
    running = any_hidden_job_running()
    status_line = ""
    if running:
        run = get_week_plan_run_status() or get_program_review_run_status() or {}
        status_line = (
            f"\n\n⏳ Сейчас уже выполняется ({ui.esc(run.get('scope'))}). "
            "Новый форс недоступен."
        )

    if kind == "program_review":
        async with SessionLocal() as session:
            advice = await load_stored_advice(session)
            fp = await load_stored_fingerprint(session)
            from app.services.crew import fix_active_crew
            from app.services.program_changelog import (
                CHANGE_LOG_LIMIT,
                format_change_line,
                list_program_changes,
            )

            actor = await get_or_create_user(
                session,
                callback.from_user.id,
                callback.from_user.full_name or "Admin",
            )
            await fix_active_crew(session, actor)
            await session.commit()
            changes = await list_program_changes(
                session, limit=CHANGE_LOG_LIMIT, crew_id=actor.active_crew_id
            )
        preview = (advice or "")[:600]
        fp_s = (fp or "—")[:16]
        if changes:
            log_block = "\n".join(
                f"· {ui.esc(format_change_line(c))}" for c in reversed(changes)
            )
        else:
            log_block = "· (пока пусто)"
        await safe_edit_text(
            callback.message,
            f"{ui.b(HIDDEN_JOBS[kind])}\n\n"
            f"Общий разбор программы — без данных атлетов.\n"
            f"Fingerprint: <code>{ui.esc(fp_s)}</code>\n"
            f"{'✅ Есть сохранённый совет.' if advice else '⚪ Совета ещё нет.'}"
            f"{status_line}\n\n"
            f"{ui.b('Последние изменения программы')}\n"
            f"{log_block}\n\n"
            + (f"{ui.pre(preview, limit=500)}" if preview else ""),
            reply_markup=admin_hidden_program_review_kb(running=running),
        )
        await callback.answer()
        return

    ws = target_week_start()
    await safe_edit_text(
        callback.message,
        f"{ui.b(HIDDEN_JOBS[kind])}\n\n"
        f"План kg / reps / RPE на неделю с "
        f"<b>{ui.format_user_date(ws)}</b> (пн).\n"
        f"Кому прогнать?{status_line}",
        reply_markup=admin_hidden_week_plan_kb(running=running),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:hidden:go:"))
async def adm_hidden_go(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    # adm:hidden:go:week_plan:all|me  OR  adm:hidden:go:program_review:force
    parts = callback.data.split(":")
    if len(parts) < 5:
        await callback.answer("Битые данные", show_alert=True)
        return
    kind = parts[3]
    scope = parts[4]
    from app.keyboards import admin_hidden_kb, admin_hidden_result_kb
    from app.services.program_review import (
        any_hidden_job_running,
        force_program_review,
        load_run_history as load_pr_history,
    )
    from app.services.week_plan import (
        HIDDEN_JOBS,
        force_week_plan,
        format_hidden_status_html,
        load_run_history,
    )

    if kind not in HIDDEN_JOBS:
        await callback.answer("?", show_alert=True)
        return

    async def _merged_hist() -> list:
        async with SessionLocal() as session:
            hist_wp = await load_run_history(session)
            hist_pr = await load_pr_history(session)
        return sorted(
            [{**h, "job": h.get("job") or "week_plan"} for h in hist_wp]
            + [{**h, "job": h.get("job") or "program_review"} for h in hist_pr],
            key=lambda x: str(x.get("at") or ""),
            reverse=True,
        )

    if any_hidden_job_running():
        await callback.answer("Уже выполняется — подожди", show_alert=True)
        from app.services.hidden_status_live import paint_hidden_status

        await paint_hidden_status(callback.message, start_live=True)
        return

    from app.services.hidden_status_live import (
        start_hidden_status_live,
        stop_hidden_status_live,
    )

    if kind == "program_review":
        await callback.answer("Разбираю программу…")
        try:
            await safe_edit_text(
                callback.message,
                format_hidden_status_html(history=await _merged_hist()),
                reply_markup=admin_hidden_kb(running=True),
            )
        except Exception:
            pass
        start_hidden_status_live(
            callback.bot,
            callback.message.chat.id,
            callback.message.message_id,
            wait_start=True,
        )
        report: dict = {}
        try:
            status, report = await force_program_review(
                callback.bot,
                admin_telegram_id=callback.from_user.id,
            )
        except Exception as exc:
            status = f"Ошибка: {exc}"[:300]
            report = {}
        stop_hidden_status_live()
        text = f"{ui.BTN_ADM_HIDDEN_AI}\n\n{status}"
        advice = (report.get("advice") or "")[:1500]
        if advice:
            from app.services.program_review import format_advice_html

            text += f"\n\n{ui.b('Совет ИИ')}\n{format_advice_html(advice)}"
        if len(text) > 4000:
            text = text[:3990] + "…"
        kb = admin_hidden_kb(running=False)
        try:
            await safe_edit_text(callback.message, text, reply_markup=kb)
        except Exception:
            await callback.message.answer(text, reply_markup=kb)
        return

    if kind != "week_plan":
        await callback.answer("?", show_alert=True)
        return

    only_id = user.id if scope == "me" else None
    await callback.answer("Считаю план…")
    async with SessionLocal() as session:
        hist = await load_run_history(session)
    try:
        await safe_edit_text(
            callback.message,
            format_hidden_status_html(history=hist),
            reply_markup=admin_hidden_kb(running=True),
        )
    except Exception:
        pass
    start_hidden_status_live(
        callback.bot,
        callback.message.chat.id,
        callback.message.message_id,
        wait_start=True,
    )
    report = {}
    try:
        status, report = await force_week_plan(
            callback.bot,
            admin_telegram_id=callback.from_user.id,
            only_user_id=only_id,
        )
    except Exception as exc:
        status = f"Ошибка: {exc}"[:300]
        report = {}
    stop_hidden_status_live()
    kb = admin_hidden_result_kb(report)
    try:
        await safe_edit_text(
            callback.message,
            f"{ui.BTN_ADM_HIDDEN_AI}\n\n{status}",
            reply_markup=kb,
        )
    except Exception:
        await callback.message.answer(
            f"{ui.BTN_ADM_HIDDEN_AI}\n\n{status}", reply_markup=kb
        )


@router.callback_query(F.data == "adm:hidden:last")
async def adm_hidden_last(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.keyboards import admin_hidden_result_kb
    from app.services.week_plan import format_batch_summary, load_last_force_preview

    async with SessionLocal() as session:
        store = await load_last_force_preview(session)
    if not store:
        await callback.answer("Нет сохранённого результата", show_alert=True)
        return
    fake_report = {
        "week_start": store.get("week_start"),
        "athletes": len(store.get("athletes") or []),
        "ok_athletes": sum(1 for a in (store.get("athletes") or []) if a.get("ok")),
        "exercises_saved": sum(int(a.get("saved") or 0) for a in (store.get("athletes") or [])),
        "target_exercise_n": "?",
        "results": store.get("athletes") or [],
    }
    text = format_batch_summary(fake_report)
    await safe_edit_text(
        callback.message,
        f"{ui.BTN_ADM_HIDDEN_AI}\n\n{text}",
        reply_markup=admin_hidden_result_kb(fake_report),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:hidden:raw:"))
async def adm_hidden_raw(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    # adm:hidden:raw:{user_id}:{chunk}
    parts = callback.data.split(":")
    if len(parts) < 5:
        await callback.answer("Битые данные", show_alert=True)
        return
    try:
        user_id = int(parts[3])
        chunk = int(parts[4])
    except ValueError:
        await callback.answer("Битые данные", show_alert=True)
        return
    from app.keyboards import admin_hidden_raw_chunk_kb
    from app.services.week_plan import (
        PREVIEW_CHUNK,
        load_last_force_preview,
        preview_athlete_raw,
    )

    async with SessionLocal() as session:
        store = await load_last_force_preview(session)
    if not store:
        await callback.answer("Нет сохранённого превью", show_alert=True)
        return
    label, raw = preview_athlete_raw(store, user_id)
    total = max(1, (len(raw) + PREVIEW_CHUNK - 1) // PREVIEW_CHUNK)
    chunk = max(0, min(chunk, total - 1))
    piece = raw[chunk * PREVIEW_CHUNK : (chunk + 1) * PREVIEW_CHUNK]
    header = f"📜 Превью · {ui.esc(label)} · {chunk + 1}/{total}\n\n"
    text = ui.pre_chunk(header, piece)
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=admin_hidden_raw_chunk_kb(
            user_id,
            chunk,
            has_prev=chunk > 0,
            has_next=chunk + 1 < total,
        ),
    )
    await callback.answer()


@router.callback_query(F.data == "adm:chats")
@router.callback_query(F.data.startswith("adm:chats:p:"))
async def adm_chats(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    page = 0
    if callback.data and callback.data.startswith("adm:chats:p:"):
        try:
            page = int(callback.data.split(":")[-1])
        except ValueError:
            page = 0
    async with SessionLocal() as session:
        probes = await refresh_destinations(callback.bot, session)
    await state.update_data(adm_chat_dests=[{"chat_id": p.chat_id, "title": p.title, "kind": p.kind, "can_write": p.can_write} for p in probes])
    text = format_chats_report(probes)
    if len(text) > 3500:
        text = text[:3490] + "…"
    from aiogram.exceptions import TelegramBadRequest

    try:
        await callback.message.edit_text(
            text, reply_markup=admin_chats_kb(probes, page=page)
        )
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc):
            raise
    await callback.answer()


@router.callback_query(F.data.startswith("adm:chat:to:"))
async def adm_chat_compose_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    raw = callback.data.removeprefix("adm:chat:to:")
    try:
        chat_id = int(raw)
    except ValueError:
        await callback.answer("Некорректный чат", show_alert=True)
        return
    data = await state.get_data()
    dests = data.get("adm_chat_dests") or []
    dest = next((d for d in dests if int(d["chat_id"]) == chat_id), None)
    title = (dest or {}).get("title") or str(chat_id)
    kind = (dest or {}).get("kind") or "?"
    can_write = (dest or {}).get("can_write", True)
    if dest is not None and not can_write:
        await callback.answer(
            "Сейчас писать нельзя (бот не в чате / заблокирован).",
            show_alert=True,
        )
        return
    await state.set_state(AdminSG.compose_chat)
    await state.update_data(compose_chat_id=chat_id, compose_chat_title=title)
    kind_label = "группу" if kind == "group" else "личку"
    await callback.message.answer(
        f"Сообщение в {kind_label} <b>{ui.esc(title)}</b>\n"
        f"id <code>{chat_id}</code>\n\n"
        "Пришли текст одним сообщением (HTML можно).",
        reply_markup=admin_compose_cancel_kb(),
    )
    await callback.answer()


@router.callback_query(F.data == "adm:chat:cancel")
async def adm_chat_compose_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    await state.clear()
    await callback.message.edit_text("Отменено. Вернись в «Чаты бота» из админки.")
    await callback.answer("Отменено")


@router.message(AdminSG.compose_chat)
async def adm_chat_compose_send(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _full_admin(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    data = await state.get_data()
    chat_id = data.get("compose_chat_id")
    title = data.get("compose_chat_title") or str(chat_id)
    text = (message.text or message.caption or "").strip()
    if chat_id is None:
        await state.clear()
        await message.answer("Цель потеряна — открой «Чаты бота» снова.")
        return
    if not text:
        await message.answer("Нужен текст. Или нажми «Отмена».")
        return
    try:
        await message.bot.send_message(int(chat_id), text)
    except Exception as exc:
        await message.answer(
            f"Не отправилось в <b>{ui.esc(title)}</b>: <code>{ui.esc(type(exc).__name__)}</code>\n"
            f"{ui.esc(str(exc)[:300])}"
        )
        return
    await state.clear()
    await message.answer(f"Отправлено в <b>{ui.esc(title)}</b> (<code>{chat_id}</code>).")


@router.callback_query(F.data == "adm:users")
async def adm_users(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    async with SessionLocal() as session:
        users = list((await session.execute(select(User).order_by(User.id))).scalars().all())
    await callback.message.edit_text(
        f"{ui.b(ui.BTN_ADM_USERS)}\n"
        "Тап по строке — доступ к программе "
        "(шаблоны, текущие, архив, график).\n"
        "<i>⭐ admin — полный доступ из ADMIN_TELEGRAM_IDS.</i>",
        reply_markup=admin_users_kb(users),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:u:prog:"))
async def adm_toggle_program_admin(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    user_id = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        target = await session.get(User, user_id)
        if not target:
            await callback.answer("Не найден", show_alert=True)
            return
        if target.is_admin:
            await callback.answer("Это полный админ", show_alert=True)
            return
        target.is_program_admin = not bool(target.is_program_admin)
        await session.commit()
        users = list((await session.execute(select(User).order_by(User.id))).scalars().all())
        state = "включён" if target.is_program_admin else "выключен"
        name = target.display_name
    await callback.message.edit_text(
        f"{ui.b(ui.BTN_ADM_USERS)}\n"
        f"<b>{ui.esc(name)}</b> · программа <b>{state}</b>\n"
        "Тап по строке — вкл/выкл.\n"
        "<i>⭐ admin — полный доступ из ADMIN_TELEGRAM_IDS.</i>",
        reply_markup=admin_users_kb(users),
    )
    await callback.answer(f"Программа: {state}")


async def _prog_access_users_view() -> tuple[str, InlineKeyboardMarkup]:
    from app.db.models import Crew, CrewMember
    from app.keyboards import admin_prog_access_users_kb

    async with SessionLocal() as session:
        users = list(
            (
                await session.execute(
                    select(User).where(User.onboarding_done.is_(True)).order_by(User.id)
                )
            ).scalars().all()
        )
        crews = {c.id: c for c in (await session.execute(select(Crew))).scalars().all()}
        counts: dict[int, int] = {}
        for (uid,) in (await session.execute(select(CrewMember.user_id))).all():
            counts[int(uid)] = counts.get(int(uid), 0) + 1
    rows = []
    for u in users:
        active = crews.get(u.active_crew_id) if u.active_crew_id else None
        n = counts.get(u.id, 0)
        label = f"{u.display_name} · {active.name if active else '—'}"
        if n > 1:
            label += f" (+{n - 1})"
        rows.append((u.id, label))
    text = (
        f"{ui.b(ui.BTN_ADM_PROG_ACCESS)}\n\n"
        "Человек · активная программа (+ сколько ещё доступно).\n"
        "Тап — выбрать, какие программы ему доступны."
    )
    return text, admin_prog_access_users_kb(rows)


async def _prog_access_user_view(user_id: int) -> tuple[str, InlineKeyboardMarkup] | None:
    from app.db.models import CrewKind, CrewMember
    from app.keyboards import admin_prog_access_user_kb
    from app.services.crew import crew_ids_with_templates, list_crews

    async with SessionLocal() as session:
        target = await session.get(User, user_id)
        if target is None:
            return None
        members = {
            int(cid): bool(manual)
            for cid, manual in (
                await session.execute(
                    select(CrewMember.crew_id, CrewMember.manual).where(
                        CrewMember.user_id == user_id
                    )
                )
            ).all()
        }
        crews = [
            c
            for c in await list_crews(session)
            if c.kind == CrewKind.group or c.id in members
        ]
        filled = await crew_ids_with_templates(session, [c.id for c in crews])
        name = target.display_name
        active_id = target.active_crew_id
    active = next((c for c in crews if c.id == active_id), None)
    lines = [
        f"{ui.b(ui.BTN_ADM_PROG_ACCESS)} · {ui.b(name)}",
        "",
        f"★ Активная: {ui.b(active.name) if active else '—'}",
        f"Доступно: {ui.b(len(members))}",
        "",
    ]
    for c in crews:
        if c.id not in members:
            continue
        is_group = c.kind == CrewKind.group
        tags = [ui.program_kind_label(is_group)]
        if members[c.id]:
            tags.append("выдана вручную")
        if c.id not in filled:
            tags.append("без дней")
        mark = "★" if c.id == active_id else "•"
        lines.append(f"{mark} {ui.b(c.name)} — <i>{', '.join(tags)}</i>")
    lines += [
        "",
        "<i>✅/▫️ — дать или забрать доступ. ★ — сделать активной.\n"
        "Выданные вручную не снимаются пересчётом чатов.</i>",
    ]
    programs = [(c.id, c.name, c.kind == CrewKind.group, c.id in members) for c in crews]
    return "\n".join(lines), admin_prog_access_user_kb(user_id, programs, active_id)


@router.callback_query(F.data == "adm:pa")
async def adm_prog_access(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    text, kb = await _prog_access_users_view()
    await safe_edit_text(callback.message, text, reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data.startswith("adm:pa:u:"))
async def adm_prog_access_user(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    view = await _prog_access_user_view(int(callback.data.split(":")[-1]))
    if view is None:
        await callback.answer("Не найден", show_alert=True)
        return
    await safe_edit_text(callback.message, view[0], reply_markup=view[1])
    await callback.answer()


@router.callback_query(F.data.startswith("adm:pa:t:") | F.data.startswith("adm:pa:a:"))
async def adm_prog_access_change(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    admin = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not admin:
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.db.models import Crew, CrewMember
    from app.services.crew import is_member, set_active_program, set_program_access
    from app.services.user_actions import log_action

    _, _, op, uid_s, cid_s = callback.data.split(":")
    user_id, crew_id = int(uid_s), int(cid_s)
    async with SessionLocal() as session:
        target = await session.get(User, user_id)
        crew = await session.get(Crew, crew_id)
        if target is None or crew is None:
            await callback.answer("Не найдено", show_alert=True)
            return
        crew_name = crew.name
        if op == "a":
            ok = await set_active_program(session, target, crew_id)
            toast = f"★ Активная: {crew_name}" if ok else "Сначала дай доступ"
            action = "program.admin_active"
        else:
            member = await is_member(session, crew_id, user_id)
            if member:
                total = len(
                    (
                        await session.execute(
                            select(CrewMember.id).where(CrewMember.user_id == user_id)
                        )
                    ).all()
                )
                if total <= 1:
                    await callback.answer(
                        "Это единственная программа — сначала выдай другую", show_alert=True
                    )
                    return
            ok = await set_program_access(session, target, crew_id, not member)
            toast = f"Забрал: {crew_name}" if member else f"Выдал: {crew_name}"
            action = "program.access_revoke" if member else "program.access_grant"
        await session.commit()
    if ok:
        await log_action(
            admin.id,
            action,
            detail=f"user #{user_id} · {crew_name}",
            entity_type="crew",
            entity_id=crew_id,
        )
    view = await _prog_access_user_view(user_id)
    if view is not None:
        await safe_edit_text(callback.message, view[0], reply_markup=view[1])
    await callback.answer(toast if ok else "Без изменений")


@router.callback_query(F.data == "adm:current")
@router.callback_query(F.data.startswith("adm:cur:p:"))
async def adm_current_exercises(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    actor = await _load_staff(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not actor:
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.update_data(ex_back="adm:current")
    page = 0
    if callback.data and callback.data.startswith("adm:cur:p:"):
        page = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        from app.services.crew import fix_active_crew

        await fix_active_crew(session, actor)
        items = await _list_current_exercises(session, crew_id=actor.active_crew_id)
    await callback.message.edit_text(
        f"{ui.b(ui.BTN_ADM_CURRENT)}\n"
        "Упражнения шаблонов активной тусовки.\n"
        "<i>Тап — имя, цели, перенос или удаление.</i>",
        reply_markup=current_exercises_kb(items, page=page),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:cur:ex:"))
async def adm_current_ex_open(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    if not await _load_staff(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    ex_id = int(callback.data.split(":")[-1])
    await state.update_data(ex_back="adm:current")
    async with SessionLocal() as session:
        ex = await session.get(TemplateExercise, ex_id)
        if not ex:
            await callback.answer("Упражнение удалено", show_alert=True)
            return
        tpl = await session.get(WorkoutTemplate, ex.template_id)
        text = _exercise_text(ex, tpl.name if tpl else "?")
        tpl_id = ex.template_id
    await callback.message.edit_text(
        text,
        reply_markup=exercise_edit_kb(ex_id, tpl_id, back="adm:current"),
    )
    await callback.answer()


@router.callback_query(F.data == "adm:snapshot")
async def adm_snapshot(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    text = (
        f"{ui.b(ui.BTN_ADM_SNAPSHOT)}\n\n"
        "Полный JSON для внешней нейросети:\n"
        "· программа (график + шаблоны + change_log)\n"
        "· все атлеты, сессии, сеты, заметки, BW\n"
        "· уровни силы, week_plans, memories\n"
        "· instruction для модели в начале файла\n\n"
        "<i>Файл придёт сюда в личку.</i>"
    )
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=admin_snapshot_kb(),
    )
    await callback.answer()


@router.callback_query(F.data == "adm:snapshot:dl")
async def adm_snapshot_dl(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await callback.answer("Собираю…")

    from aiogram.types import BufferedInputFile

    from app.services.backup import format_size
    from app.services.nn_export import (
        build_nn_review_export,
        nn_review_filename,
        serialize_nn_review_export,
    )

    try:
        async with typing_indicator(callback.bot, callback.message.chat.id):
            async with SessionLocal() as session:
                payload = await build_nn_review_export(session)
            data = serialize_nn_review_export(payload)
            filename = nn_review_filename()
        counts = (payload.get("meta") or {}).get("counts") or {}
        caption = (
            f"{ui.BTN_ADM_SNAPSHOT}\n"
            f"{format_size(len(data))} · "
            f"атлетов {counts.get('athletes_enriched', '?')} · "
            f"сессий {counts.get('sessions', '?')} · "
            f"сетов {counts.get('session_sets', '?')}\n"
            f"<code>{ui.esc(filename)}</code>"
        )
        await callback.message.answer_document(
            document=BufferedInputFile(data, filename=filename),
            caption=caption,
        )
    except Exception as exc:
        await callback.message.answer(
            f"❌ Не удалось собрать выгрузку: {ui.esc(str(exc)[:300])}"
        )


def _nn_num(n: object) -> str:
    try:
        return f"{int(n):,}".replace(",", " ")
    except (TypeError, ValueError):
        return str(n)


_NN_KIND_LABELS: dict[str, str] = {
    "machine_card": "фото→карта",
    "live_set": "совет",
    "chat": "чат",
    "article": "статья",
    "exercise": "упр.",
    "session": "сессия",
    "session_group": "сводка дня",
    "week": "неделя",
    "week_group": "сводка нед.",
    "week_plan": "план",
    "profile": "профиль",
    "program_review": "review",
}


def _nn_kind_label(kind: str) -> str:
    return _NN_KIND_LABELS.get(kind, kind)


def _nn_hist_day_time(when: str) -> tuple[str, str]:
    """'26.09.2026 00:24' → ('26.09', '00:24')."""
    parts = when.strip().split()
    if len(parts) >= 2:
        date_s, time_s = parts[0], parts[1][:5]
        # dd.mm.YYYY → dd.mm
        if len(date_s) >= 5 and date_s[2] == ".":
            date_s = date_s[:5]
        return date_s, time_s
    return when[:5] if when else "—", ""


def _nn_hist_cost(h: dict) -> tuple[int, str]:
    """Return (amount, unit) — Tokenn quota when measured (matches /balance)."""
    qcost = int(h.get("quota_cost") or 0)
    if qcost > 0:
        return qcost, "q"
    # Fallback only when balance delta was not recorded for this call
    toks = int(h.get("prompt_tokens") or 0) + int(h.get("output_tokens") or 0)
    return toks, "tok"


def _nn_hist_who(h: dict) -> str:
    return str(
        h.get("user_label")
        or (f"id={h.get('user_id')}" if h.get("user_id") else "?")
    )


_NN_HIST_DISPLAY = 20


def _format_nn_history_lines(history: list) -> list[str]:
    """Readable recent NN calls: by day, collapse consecutive same user+kind."""
    if not history:
        return ["<i>пока пусто</i>"]

    # Newest-first runs of (who, kind) while status ok
    runs: list[list[dict]] = []
    for h in history:
        who = _nn_hist_who(h)
        kind = str(h.get("kind") or "?")
        ok = str(h.get("status") or "?") == "ok"
        if (
            ok
            and runs
            and str(runs[-1][0].get("status") or "?") == "ok"
            and _nn_hist_who(runs[-1][0]) == who
            and str(runs[-1][0].get("kind") or "?") == kind
        ):
            runs[-1].append(h)
        else:
            runs.append([h])
        # Enough raw grouped to fill the display window
        if len(runs) >= _NN_HIST_DISPLAY:
            break

    out: list[str] = []
    prev_day: str | None = None
    shown = 0
    for run in runs:
        if shown >= _NN_HIST_DISPLAY:
            break
        head = run[0]
        when0 = ui.format_user_datetime(head.get("finished_at"))
        day, time0 = _nn_hist_day_time(when0)
        if day != prev_day:
            out.append("")
            out.append(ui.b(day))
            prev_day = day

        who = ui.esc(_nn_hist_who(head))
        kind_s = ui.esc(_nn_kind_label(str(head.get("kind") or "?")))
        st = str(head.get("status") or "?")
        ok = st == "ok"

        if len(run) == 1:
            amount, unit = _nn_hist_cost(head)
            cost_s = f"{_nn_num(amount)}{unit}"
            dur = head.get("duration_sec", 0)
            try:
                dur_s = f"{float(dur):.0f}с"
            except (TypeError, ValueError):
                dur_s = f"{dur}с"
            if ok:
                out.append(
                    f"<code>{ui.esc(time0)}</code>  {who} · {kind_s} · "
                    f"<b>{ui.esc(cost_s)}</b> · {ui.esc(dur_s)}"
                )
            else:
                out.append(
                    f"<code>{ui.esc(time0)}</code>  {who} · {kind_s} · "
                    f"<b>{ui.esc(st)}</b> · {ui.esc(cost_s)}"
                )
                if head.get("error"):
                    err = str(head["error"]).replace("\n", " ")[:72]
                    out.append(f"   ↳ <i>{ui.esc(err)}</i>")
            shown += 1
            continue

        # Collapsed burst — prefer quota units when any sample has them
        when_last = ui.format_user_datetime(run[-1].get("finished_at"))
        _, time1 = _nn_hist_day_time(when_last)
        use_q = any(int(x.get("quota_cost") or 0) > 0 for x in run)
        total = 0
        for x in run:
            amount, unit = _nn_hist_cost(x)
            if use_q and unit != "q":
                continue
            if not use_q and unit != "tok":
                continue
            total += amount
        unit = "q" if use_q else "tok"
        span = (
            f"{time1}–{time0}"
            if time1 and time0 and time1 != time0
            else (time0 or time1 or "")
        )
        out.append(
            f"<code>{ui.esc(time0)}</code>  {who} · {kind_s} "
            f"×{len(run)} · <b>{ui.esc(_nn_num(total) + unit)}</b>"
            f" · <i>{ui.esc(span)}</i>"
        )
        shown += 1

    while out and out[0] == "":
        out.pop(0)
    return out


def _format_nn_load(data: dict | None) -> str:
    if not data:
        return (
            f"{ui.b(ui.BTN_ADM_NN_LOAD)}\n\n"
            "Коуч недоступен (выключен / нет ключа / ошибка).\n"
            "Запросы пользователей не принимаются."
        )

    status = str(data.get("status") or "?")
    status_l = status.lower()
    if status_l == "online":
        status_mark = "🟢"
    elif status_l in {"offline", "error", "down"}:
        status_mark = "🔴"
    else:
        status_mark = "🟡"
    key_ok = "ключ ✓" if data.get("key_configured") else "ключ ✗"
    rpd_lim = data.get("rpd_limit", "?")
    rpm_lim = data.get("rpm_limit", "?")
    day_req = data.get("day_req", 0)
    rpm = data.get("rpm", 0)
    tok_in = data.get("day_tok_in", 0)
    tok_out = data.get("day_tok_out", 0)
    by_kind = data.get("by_kind") or {}
    last_429 = data.get("last_429")
    if last_429:
        q = last_429.get("quota_id") or "?"
        qv = last_429.get("quota_value") or "?"
        last_429_s = f"{q}={qv}"
    else:
        last_429_s = "—"

    plabel = data.get("provider_label") or data.get("provider") or "?"
    model = data.get("model") or "?"
    manual = data.get("coach_enabled")
    env_on = data.get("env_nn_enabled", True)
    if manual is False:
        switch_s = "ИИ <b>ВЫКЛ</b>"
    else:
        switch_s = "ИИ <b>ВКЛ</b>"
    if not env_on:
        switch_s += " · <code>NN_ENABLED=false</code>"

    lines = [
        f"{ui.b(ui.BTN_ADM_NN_LOAD)}",
        "",
        f"{ui.b(plabel)} · <code>{ui.esc(model)}</code>",
        f"{status_mark} {ui.esc(status)} · {key_ok} · {switch_s}",
    ]

    providers = data.get("providers") or []
    if providers:
        lines.append("")
        lines.append(ui.b("Провайдеры"))
        for p in providers:
            active = bool(p.get("active"))
            mark = "▸" if active else "·"
            label = ui.esc(p.get("label") or "?")
            pmodel = ui.esc(p.get("model") or "?")
            if not p.get("configured"):
                st = "нет ключа"
            elif p.get("online"):
                st = "online"
            else:
                st = "offline"
            name = f"<b>{label}</b>" if active else label
            lines.append(f"{mark} {name} · <code>{pmodel}</code> — {st}")
            if (p.get("id") or "") == "tokenn" and p.get("configured"):
                src = "БД" if p.get("key_source") == "db" else ".env"
                mask = ui.esc(p.get("key_mask") or "—")
                lines.append(f"   ключ <code>{mask}</code> · {src}")

    rpd_left = data.get("rpd_left")
    if rpd_left is None and isinstance(rpd_lim, int) and isinstance(day_req, int):
        rpd_left = max(0, rpd_lim - day_req)
    day_429 = int(data.get("day_429") or 0)
    lines.append("")
    lines.append(ui.b("Сегодня"))
    lines.append(
        f"req  <code>{_nn_num(day_req)}</code> / <code>{_nn_num(rpd_lim)}</code>"
        f"  · осталось ~<code>{_nn_num(rpd_left)}</code>"
    )
    lines.append(
        f"tok  <code>{_nn_num(tok_in)}</code> in → <code>{_nn_num(tok_out)}</code> out"
    )
    lines.append(f"rpm  <code>{rpm}</code> / <code>{rpm_lim}</code>")
    if by_kind:
        kind_bits = " · ".join(
            f"<code>{ui.esc(k)}</code> {_nn_num(v)}" for k, v in sorted(by_kind.items())
        )
        lines.append(f"типы {kind_bits}")
    else:
        lines.append("типы —")
    if day_429:
        lines.append(
            f"429  <b>{day_429}</b> · последний <code>{ui.esc(last_429_s)}</code>"
        )
    else:
        lines.append("429  0")

    sched = data.get("digest_schedule") or {}
    if sched:
        lines.append("")
        lines.append(ui.b("Расписание"))
        lines.append(
            f"сводка+session_group · ~{sched.get('recap_hour', '?')}:00"
        )
        lines.append(
            f"week/week_group · {ui.esc(sched.get('week_digest_weekday_name', '?'))} "
            f"~{sched.get('week_digest_hour', '?')}:00"
        )
        soon = sched.get("coming_soon") or []
        if soon:
            lines.append(f"скоро · {ui.esc(', '.join(str(x) for x in soon))}")

    remain_quota = data.get("remain_quota")
    kind_estimates = data.get("kind_estimates") or {}
    estimates = data.get("estimates") or {}
    if remain_quota is not None or kind_estimates or estimates:
        lines.append("")
        lines.append(ui.b("Баланс Tokenn"))
        if remain_quota is not None:
            lines.append(f"<code>{_nn_num(remain_quota)}</code> quota")
        lines.append(
            "<i>остаток ≈ сколько таких вызовов влезет в баланс (единицы quota)</i>"
        )
        if kind_estimates:
            items = sorted(
                kind_estimates.items(),
                key=lambda kv: (
                    -(int(kv[1].get("n") or 0)),
                    str(kv[1].get("label") or kv[0]),
                ),
            )
            for kind, est in items:
                label = est.get("label") or _nn_kind_label(kind)
                rem = est.get("remaining")
                avg = est.get("avg")
                n = est.get("n", 0)
                unit = est.get("unit") or "quota"
                if unit == "tokens":
                    unit = "tok"
                fb = " ·fb" if est.get("fallback") else ""
                rem_s = "—" if rem is None else f"~{_nn_num(rem)}"
                avg_s = f"avg {_nn_num(avg)} {unit}" if avg else "avg —"
                lines.append(
                    f"· {ui.esc(label)} · <b>{rem_s}</b>"
                    f"  <code>{avg_s}, n={n}{fb}</code>"
                )
        elif estimates:
            labels = {
                "live_set": "совет подхода",
                "profile": "профиль / неделя",
                "other": "прочее",
            }
            for key in ("live_set", "profile", "other"):
                est = estimates.get(key) or {}
                rem = est.get("remaining")
                avg = est.get("avg")
                n = est.get("n", 0)
                unit = est.get("unit") or "quota"
                if unit == "tokens":
                    unit = "tok"
                fb = " fallback" if est.get("fallback") else ""
                rem_s = "—" if rem is None else f"~{_nn_num(rem)}"
                avg_s = f"avg {_nn_num(avg)} {unit}" if avg else "avg —"
                lines.append(
                    f"· {labels[key]} · <b>{rem_s}</b>"
                    f"  <code>{avg_s}, n={n}{fb}</code>"
                )

    lines.append("")
    lines.append(ui.b("История"))
    lines.extend(_format_nn_history_lines(data.get("history") or []))

    lines.append("")
    lines.append(
        "<i>Кнопки ниже. Soft RPD — лимит бота · q/quota — единицы Tokenn /balance.</i>"
    )
    text = "\n".join(lines)
    if len(text) > 3900:
        text = text[:3890] + "…"
    return text


@router.callback_query(F.data == "adm:nnload")
async def adm_nn_load(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    from aiogram.exceptions import TelegramBadRequest

    from app.keyboards import admin_nn_load_kb
    from app.services.nn_client import (
        fetch_nn_load,
        get_nn_status,
        invalidate_status_cache,
    )
    from app.services.plan_calibration import get_calibration_sessions

    invalidate_status_cache()
    await get_nn_status(force=True)
    data = await fetch_nn_load()
    async with SessionLocal() as session:
        calib_n = await get_calibration_sessions(session)
    text = _format_nn_load(data)
    text = (
        f"{text}\n\n"
        f"{ui.b('Калибровка плана')}: {calib_n} трен. с упражнением "
        f"до «ругани» за отклонение от ИИ-плана."
    )
    if len(text) > 3900:
        text = text[:3890] + "…"
    providers = (data or {}).get("providers") or []
    coach_on = bool((data or {}).get("coach_enabled", True))
    try:
        await callback.message.edit_text(
            text,
            reply_markup=admin_nn_load_kb(
                providers=providers,
                coach_enabled=coach_on,
                calibration_sessions=calib_n,
            ),
        )
        await callback.answer("Обновлено")
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc):
            await callback.answer("Без изменений")
        else:
            raise


@router.callback_query(F.data.regexp(r"^adm:nndyn:(kind|user):(7|14|30)$"))
async def adm_nn_dyn(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    from aiogram.exceptions import TelegramBadRequest

    from app.keyboards import admin_nn_dyn_kb
    from app.services.coach_usage import format_usage_dynamics_html, usage_dynamics

    parts = callback.data.split(":")
    mode = parts[2]
    days = int(parts[3])
    async with SessionLocal() as session:
        data = await usage_dynamics(session, days=days)
    text = format_usage_dynamics_html(data, mode=mode)
    try:
        await callback.message.edit_text(
            text,
            reply_markup=admin_nn_dyn_kb(mode=mode, days=days),
        )
        await callback.answer()
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc):
            await callback.answer("Без изменений")
        else:
            raise


@router.callback_query(F.data.startswith("adm:nncal:"))
async def adm_nn_calibration_set(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    try:
        n = int(callback.data.split(":")[-1])
    except ValueError:
        await callback.answer("?", show_alert=True)
        return
    from app.keyboards import admin_nn_load_kb
    from app.services.nn_client import fetch_nn_load
    from app.services.plan_calibration import set_calibration_sessions

    async with SessionLocal() as session:
        calib_n = await set_calibration_sessions(session, n)
    data = await fetch_nn_load()
    text = _format_nn_load(data)
    text = (
        f"{text}\n\n"
        f"{ui.b('Калибровка плана')}: {calib_n} трен. с упражнением "
        f"до «ругани» за отклонение от ИИ-плана."
    )
    if len(text) > 3900:
        text = text[:3890] + "…"
    providers = (data or {}).get("providers") or []
    coach_on = bool((data or {}).get("coach_enabled", True))
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=admin_nn_load_kb(
            providers=providers,
            coach_enabled=coach_on,
            calibration_sessions=calib_n,
        ),
    )
    await callback.answer(f"{calib_n} трен.")


_NN_LOG_PAGE = 8
_NN_CHUNK = 3400


@router.callback_query(F.data == "adm:nnprompts")
async def adm_nn_prompts(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.keyboards import admin_nn_prompts_kb
    from app.services.coach_prompts import list_prompt_catalog

    catalog = list_prompt_catalog()
    items = [(k, t) for k, t, _ in catalog]
    await safe_edit_text(
        callback.message,
        f"{ui.BTN_ADM_NN_PROMPTS}\n"
        "Ядро правил + задачи (view). Override: prompt_core_rules / prompt_task_*. "
        "Тон — в «Личности бота».\n"
        f"«{ui.BTN_ADM_NN_DIALOG_HIST}» — сколько последних реплик уходит в week/month/exercise и в чат.",
        reply_markup=admin_nn_prompts_kb(items),
    )
    await callback.answer()


async def _tools_places_screen(callback: CallbackQuery) -> None:
    from app.keyboards import admin_tools_places_kb
    from app.services.agent.tool_policy import (
        PLACE_LABELS_RU,
        PLACES,
        catalog_names,
        get_enabled,
        is_customized,
    )

    counts: dict[str, tuple[int, int]] = {}
    lines = [f"{ui.BTN_ADM_NN_TOOLS}", ""]
    async with SessionLocal() as session:
        for place in PLACES:
            enabled = await get_enabled(session, place)
            total = len(catalog_names(place))
            on = len(enabled)
            counts[place] = (on, total)
            custom = await is_customized(session, place)
            label = PLACE_LABELS_RU.get(place, place)
            tag = "кастом" if custom else "defaults"
            lines.append(f"· {label}: <code>{on}/{total}</code> · {tag}")
    lines.extend(
        [
            "",
            "Выключенный тулз модель не видит (schema + prompt).",
            "Личка / группа: на «совет» остаются только read-only из включённых;",
            "на «измени…» — все включённые.",
        ]
    )
    await safe_edit_text(
        callback.message,
        "\n".join(lines),
        reply_markup=admin_tools_places_kb(counts),
    )


async def _tools_list_screen(
    callback: CallbackQuery, *, place: str, page: int = 0
) -> None:
    from app.keyboards import admin_tools_list_kb
    from app.services.agent.tool_policy import (
        ATHLETE_PLACES,
        PLACE_LABELS_RU,
        PLACES,
        catalog_for,
        get_enabled,
        is_customized,
    )

    if place not in PLACES:
        await callback.answer("Неизвестное место", show_alert=True)
        return
    async with SessionLocal() as session:
        enabled = await get_enabled(session, place)
        custom = await is_customized(session, place)
    tools = catalog_for(place)
    names = [t.name for t in tools]
    on = len(enabled)
    total = len(names)
    label = PLACE_LABELS_RU.get(place, place)
    hint = ""
    if place in ATHLETE_PLACES:
        hint = (
            "\nНа совет — только get_*/search/list из включённых; "
            "на правки — все включённые."
        )
    text = (
        f"{ui.BTN_ADM_NN_TOOLS} · {ui.b(label)}\n"
        f"Вкл: <code>{on}/{total}</code> · "
        f"{'кастом' if custom else 'defaults'}"
        f"{hint}\n\n"
        "Тап по строке — вкл/выкл."
    )
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=admin_tools_list_kb(
            place=place, names=names, enabled=enabled, page=page
        ),
    )


@router.callback_query(F.data == "adm:tools")
async def adm_tools_home(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await _tools_places_screen(callback)
    await callback.answer()


@router.callback_query(F.data.regexp(r"^adm:tools:p:(chat|chat_group|chat_admin):\d+$"))
async def adm_tools_place(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or not callback.data:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")
    place = parts[3]
    page = int(parts[4])
    await _tools_list_screen(callback, place=place, page=page)
    await callback.answer()


@router.callback_query(
    F.data.regexp(r"^adm:tools:t:(chat|chat_group|chat_admin):\d+:[a-z0-9_]+$")
)
async def adm_tools_toggle(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or not callback.data:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    # adm:tools:t:{place}:{page}:{name}
    parts = callback.data.split(":")
    place = parts[3]
    page = int(parts[4])
    name = parts[5]
    async with SessionLocal() as session:
        from app.services.agent.tool_policy import get_enabled, set_tool_enabled

        cur = await get_enabled(session, place)
        on = name not in cur
        try:
            await set_tool_enabled(session, place, name, on)
            await session.commit()
        except ValueError as e:
            await callback.answer(str(e)[:180], show_alert=True)
            return
    await _tools_list_screen(callback, place=place, page=page)
    await callback.answer("вкл" if on else "выкл")


@router.callback_query(
    F.data.regexp(r"^adm:tools:reset:(chat|chat_group|chat_admin)$")
)
async def adm_tools_reset(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or not callback.data:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    place = callback.data.rsplit(":", 1)[-1]
    async with SessionLocal() as session:
        from app.services.agent.tool_policy import reset_place

        await reset_place(session, place)
        await session.commit()
    await _tools_list_screen(callback, place=place, page=0)
    await callback.answer("Defaults")


def _format_nn_dialog_hist_text(*, digest: int, chat: int) -> str:
    return (
        f"{ui.BTN_ADM_NN_DIALOG_HIST}\n\n"
        f"{ui.b('Разборы')} (week / month / exercise): "
        f"<code>{digest}</code> последних реплик из общего диалога.\n"
        f"{ui.b('Чат')} («Спросить тренера»): "
        f"<code>{chat}</code> последних реплик.\n\n"
        "0 = без истории (только свежий JSON + промпт).\n"
        "live_set / session историю не берут — всегда 0.\n"
        "Первый ряд кнопок — разборы, второй — чат."
    )


@router.callback_query(F.data == "adm:nnhist")
async def adm_nn_dialog_hist(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.keyboards import admin_nn_dialog_hist_kb
    from app.services.nn_dialog_settings import get_dialog_history_limits

    async with SessionLocal() as session:
        limits = await get_dialog_history_limits(session)
    await safe_edit_text(
        callback.message,
        _format_nn_dialog_hist_text(digest=limits.digest, chat=limits.chat),
        reply_markup=admin_nn_dialog_hist_kb(
            digest=limits.digest, chat=limits.chat
        ),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:nnhist:"))
async def adm_nn_dialog_hist_set(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    # adm:nnhist:d:N  or  adm:nnhist:c:N
    parts = callback.data.split(":")
    if len(parts) != 4 or parts[2] not in {"d", "c"}:
        await callback.answer("?", show_alert=True)
        return
    try:
        n = int(parts[3])
    except ValueError:
        await callback.answer("?", show_alert=True)
        return
    from app.keyboards import admin_nn_dialog_hist_kb
    from app.services.nn_dialog_settings import (
        get_dialog_history_limits,
        set_dialog_history_chat,
        set_dialog_history_digest,
    )

    async with SessionLocal() as session:
        if parts[2] == "d":
            await set_dialog_history_digest(session, n)
        else:
            await set_dialog_history_chat(session, n)
        limits = await get_dialog_history_limits(session)
    await safe_edit_text(
        callback.message,
        _format_nn_dialog_hist_text(digest=limits.digest, chat=limits.chat),
        reply_markup=admin_nn_dialog_hist_kb(
            digest=limits.digest, chat=limits.chat
        ),
    )
    label = "разборы" if parts[2] == "d" else "чат"
    await callback.answer(f"{label}: {n}")


def _articles_list_text(topics, *, slots_line: str, hour: int | None = None) -> str:
    from app.services.articles import format_articles_list_html

    return format_articles_list_html(topics, slots_line=slots_line, hour=hour)


async def _render_articles_list(callback: CallbackQuery, state: FSMContext) -> None:
    from app.keyboards import admin_articles_kb
    from app.services.articles import (
        format_global_slots_line,
        get_slot_hour,
        get_slot_weekdays,
        list_topics,
    )

    await state.clear()
    async with SessionLocal() as session:
        topics = await list_topics(session)
        await session.commit()  # persist backfilled slots
        days = await get_slot_weekdays(session)
        hour = await get_slot_hour(session)
        slots_line = format_global_slots_line(days, hour)
    await safe_edit_text(
        callback.message,
        _articles_list_text(topics, slots_line=slots_line, hour=hour),
        reply_markup=admin_articles_kb(topics),
    )


async def _render_article_detail(callback: CallbackQuery, topic_id: int) -> None:
    from app.keyboards import admin_article_detail_kb
    from app.services.articles import format_topic_card_html, get_slot_hour, get_topic

    async with SessionLocal() as session:
        topic = await get_topic(session, topic_id)
        if not topic:
            await callback.answer("Нет темы", show_alert=True)
            return
        hour = await get_slot_hour(session)
        text = format_topic_card_html(topic, slot_hour=hour)
        active = bool(topic.active)
        sent = topic.last_sent_at is not None
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=admin_article_detail_kb(topic_id, active=active, sent=sent),
    )


async def _render_global_slots(callback: CallbackQuery) -> None:
    from app.keyboards import admin_article_global_slots_kb
    from app.services.articles import (
        format_global_slots_line,
        get_slot_hour,
        get_slot_weekdays,
    )

    async with SessionLocal() as session:
        days = await get_slot_weekdays(session)
        hour = await get_slot_hour(session)
    await safe_edit_text(
        callback.message,
        f"{ui.b('Слоты рассылки статей')}\n"
        f"{ui.esc(format_global_slots_line(days, hour))}\n\n"
        "В эти дни @ час уходит по одной статье из очереди. "
        "Новая тема занимает ближайший свободный слот.",
        reply_markup=admin_article_global_slots_kb(days, hour),
    )


@router.callback_query(F.data == "adm:articles")
async def adm_articles(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await _render_articles_list(callback, state)
    await callback.answer()


@router.callback_query(F.data == "adm:article:new")
async def adm_article_new(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(AdminSG.article_title)
    await safe_edit_text(
        callback.message,
        f"{ui.b('Новая тема')}\n\nНазвание статьи (коротко):",
    )
    await callback.answer()


@router.message(AdminSG.article_title)
async def adm_article_title(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _full_admin(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    title = (message.text or "").strip()
    if not title:
        await message.answer("Нужно название.")
        return
    await state.update_data(article_title=title[:100])
    await state.set_state(AdminSG.article_brief)
    await message.answer(
        "Бриф для ИИ (о чём писать, акценты, ограничения). "
        "Можно коротко — потом отредактируешь."
    )


@router.message(AdminSG.article_brief)
async def adm_article_brief(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _full_admin(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    brief = (message.text or "").strip()
    data = await state.get_data()
    title = (data.get("article_title") or "").strip()
    if not title:
        await state.clear()
        await message.answer("Сбой — начни заново из Статьи.")
        return
    from app.keyboards import admin_article_detail_kb
    from app.services.articles import create_topic, format_topic_card_html, get_topic

    async with SessionLocal() as session:
        topic = await create_topic(session, title=title, brief=brief)
        await session.commit()
        topic = await get_topic(session, topic.id)
        assert topic is not None
        from app.services.articles import get_slot_hour

        hour = await get_slot_hour(session)
        text = format_topic_card_html(topic, slot_hour=hour)
        tid = topic.id
        active = bool(topic.active)
        sent = topic.last_sent_at is not None
        slot_hint = ""
        if topic.scheduled_on is not None:
            from app.services.articles import format_slot_date

            slot_hint = (
                f"\n\nСлот: <b>{format_slot_date(topic.scheduled_on)}</b> "
                f"@{hour:02d} (один раз)."
            )
    await state.clear()
    await message.answer(
        text + slot_hint + "\n\n<i>Сначала выбери получателей (группы и/или люди)</i>",
        reply_markup=admin_article_detail_kb(tid, active=active, sent=sent),
    )


@router.callback_query(F.data.regexp(r"^adm:article:et:\d+$"))
async def adm_article_edit_title_start(
    callback: CallbackQuery, state: FSMContext
) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    topic_id = int(callback.data.split(":")[-1])
    await state.set_state(AdminSG.article_edit_title)
    await state.update_data(article_edit_id=topic_id)
    await safe_edit_text(callback.message, "Новое название темы:")
    await callback.answer()


@router.message(AdminSG.article_edit_title)
async def adm_article_edit_title(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _full_admin(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    title = (message.text or "").strip()
    if not title:
        await message.answer("Пусто.")
        return
    data = await state.get_data()
    topic_id = int(data.get("article_edit_id") or 0)
    from app.keyboards import admin_article_detail_kb
    from app.services.articles import format_topic_card_html, get_topic, update_topic_fields

    async with SessionLocal() as session:
        topic = await get_topic(session, topic_id)
        if not topic:
            await state.clear()
            await message.answer("Тема не найдена")
            return
        await update_topic_fields(session, topic, title=title)
        await session.commit()
        topic = await get_topic(session, topic_id)
        assert topic is not None
        text = format_topic_card_html(topic)
        active = bool(topic.active)
        sent = topic.last_sent_at is not None
    await state.clear()
    await message.answer(
        text, reply_markup=admin_article_detail_kb(topic_id, active=active, sent=sent)
    )


@router.callback_query(F.data.regexp(r"^adm:article:eb:\d+$"))
async def adm_article_edit_brief_start(
    callback: CallbackQuery, state: FSMContext
) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    topic_id = int(callback.data.split(":")[-1])
    await state.set_state(AdminSG.article_edit_brief)
    await state.update_data(article_edit_id=topic_id)
    await safe_edit_text(callback.message, "Новый бриф для ИИ:")
    await callback.answer()


@router.message(AdminSG.article_edit_brief)
async def adm_article_edit_brief(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _full_admin(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    brief = (message.text or "").strip()
    data = await state.get_data()
    topic_id = int(data.get("article_edit_id") or 0)
    from app.keyboards import admin_article_detail_kb
    from app.services.articles import format_topic_card_html, get_topic, update_topic_fields

    async with SessionLocal() as session:
        topic = await get_topic(session, topic_id)
        if not topic:
            await state.clear()
            await message.answer("Тема не найдена")
            return
        await update_topic_fields(session, topic, brief=brief)
        await session.commit()
        topic = await get_topic(session, topic_id)
        assert topic is not None
        text = format_topic_card_html(topic)
        active = bool(topic.active)
        sent = topic.last_sent_at is not None
    await state.clear()
    await message.answer(
        text, reply_markup=admin_article_detail_kb(topic_id, active=active, sent=sent)
    )


@router.callback_query(F.data.regexp(r"^adm:article:tog:\d+$"))
async def adm_article_toggle(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    topic_id = int(callback.data.split(":")[-1])
    from app.services.articles import get_topic, update_topic_fields

    async with SessionLocal() as session:
        topic = await get_topic(session, topic_id)
        if not topic:
            await callback.answer("Нет темы", show_alert=True)
            return
        await update_topic_fields(session, topic, active=not bool(topic.active))
        await session.commit()
    await _render_article_detail(callback, topic_id)
    await callback.answer()


@router.callback_query(F.data.regexp(r"^adm:article:delok:\d+$"))
async def adm_article_del_ok(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    topic_id = int(callback.data.split(":")[-1])
    from app.services.articles import delete_topic, get_topic

    async with SessionLocal() as session:
        topic = await get_topic(session, topic_id)
        if topic:
            await delete_topic(session, topic)
            await session.commit()
    await _render_articles_list(callback, state)
    await callback.answer("Удалено")


@router.callback_query(F.data.regexp(r"^adm:article:del:\d+$"))
async def adm_article_del(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    topic_id = int(callback.data.split(":")[-1])
    from app.keyboards import admin_article_del_confirm_kb

    await safe_edit_text(
        callback.message,
        "Удалить тему безвозвратно?",
        reply_markup=admin_article_del_confirm_kb(topic_id),
    )
    await callback.answer()


@router.callback_query(F.data == "adm:articles:slots")
async def adm_articles_slots(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await _render_global_slots(callback)
    await callback.answer()


@router.callback_query(F.data.regexp(r"^adm:articles:swd:\d+$"))
async def adm_articles_slot_wd(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    wd = int(callback.data.split(":")[-1])
    from app.services.articles import get_slot_weekdays, toggle_slot_weekday

    async with SessionLocal() as session:
        before = await get_slot_weekdays(session)
        days = await toggle_slot_weekday(session, wd)
        await session.commit()
        if days == before and wd in before:
            await callback.answer("Нужен хотя бы один день", show_alert=True)
            await _render_global_slots(callback)
            return
    await _render_global_slots(callback)
    await callback.answer()


@router.callback_query(F.data.regexp(r"^adm:articles:shr:\d+$"))
async def adm_articles_slot_hr(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    hour = int(callback.data.split(":")[-1])
    from app.services.articles import set_slot_hour

    async with SessionLocal() as session:
        await set_slot_hour(session, hour)
        await session.commit()
    await _render_global_slots(callback)
    await callback.answer()


@router.callback_query(F.data == "adm:articles:shrx")
async def adm_articles_slot_hr_custom_start(
    callback: CallbackQuery, state: FSMContext
) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(AdminSG.article_hour_custom)
    await state.update_data(article_hour_scope="global")
    await safe_edit_text(callback.message, "Час слотов 0–23:")
    await callback.answer()


@router.callback_query(F.data.regexp(r"^adm:article:sched:\d+$"))
async def adm_article_sched(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    topic_id = int(callback.data.split(":")[-1])
    from app.keyboards import admin_article_sched_kb
    from app.services.articles import get_topic, list_slot_choices, topic_schedule_label

    async with SessionLocal() as session:
        topic = await get_topic(session, topic_id)
        if not topic:
            await callback.answer("Нет темы", show_alert=True)
            return
        if topic.last_sent_at is not None:
            await callback.answer("Уже отправлена", show_alert=True)
            return
        choices = await list_slot_choices(session, topic_id=topic_id)
        text = (
            f"{ui.b('Слот отправки')}\n"
            f"{ui.esc(topic.title)} · {ui.esc(topic_schedule_label(topic))}\n\n"
            "Выбери день из расписания (один раз)."
        )
        kb = admin_article_sched_kb(
            topic_id, choices, current=topic.scheduled_on
        )
    await safe_edit_text(callback.message, text, reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data.regexp(r"^adm:article:slot:\d+:\d{4}-\d{2}-\d{2}$"))
async def adm_article_slot_pick(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    from datetime import date as date_cls

    parts = callback.data.split(":")
    topic_id = int(parts[3])
    day = date_cls.fromisoformat(parts[4])
    from app.services.articles import assign_topic_slot, get_topic

    async with SessionLocal() as session:
        topic = await get_topic(session, topic_id)
        if not topic:
            await callback.answer("Нет темы", show_alert=True)
            return
        try:
            await assign_topic_slot(session, topic, day)
            await session.commit()
        except ValueError as exc:
            await callback.answer(str(exc)[:180], show_alert=True)
            return
    await _render_article_detail(callback, topic_id)
    await callback.answer("Слот назначен")


@router.message(AdminSG.article_hour_custom)
async def adm_article_hr_custom(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _full_admin(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    raw = (message.text or "").strip()
    try:
        hour = int(raw)
    except ValueError:
        await message.answer("Нужно число 0–23.")
        return
    if hour < 0 or hour > 23:
        await message.answer("Диапазон 0–23.")
        return
    from app.keyboards import admin_article_global_slots_kb
    from app.services.articles import (
        format_global_slots_line,
        get_slot_weekdays,
        set_slot_hour,
    )

    async with SessionLocal() as session:
        await set_slot_hour(session, hour)
        await session.commit()
        days = await get_slot_weekdays(session)
    await state.clear()
    await message.answer(
        f"{ui.b('Слоты рассылки статей')}\n"
        f"{ui.esc(format_global_slots_line(days, hour))}\n\n"
        "В эти дни @ час уходит по одной статье из очереди.",
        reply_markup=admin_article_global_slots_kb(days, hour),
    )


@router.callback_query(F.data.regexp(r"^adm:article:dest:\d+$"))
async def adm_article_dest(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    topic_id = int(callback.data.split(":")[-1])
    from app.keyboards import admin_article_dest_kb
    from app.services.articles import get_topic, topic_group_count, topic_user_count

    async with SessionLocal() as session:
        topic = await get_topic(session, topic_id)
        if not topic:
            await callback.answer("Нет темы", show_alert=True)
            return
        title = topic.title
        g_n = topic_group_count(topic)
        u_n = topic_user_count(topic)
    await safe_edit_text(
        callback.message,
        f"{ui.b('Куда слать')}\n{ui.esc(title)}\n\n"
        "Группы чатов и/или лички пользователей.\n"
        "<i>«Отправлено» ставится только когда сообщение дошло "
        "до выбранного получателя (не превью / не divert).</i>",
        reply_markup=admin_article_dest_kb(topic_id, groups_n=g_n, users_n=u_n),
    )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^adm:article:chats:\d+$"))
async def adm_article_chats(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    topic_id = int(callback.data.split(":")[-1])
    from app.keyboards import admin_article_chats_kb
    from app.services.articles import get_topic
    from app.services.group_chats import list_known_groups

    async with SessionLocal() as session:
        topic = await get_topic(session, topic_id)
        if not topic:
            await callback.answer("Нет темы", show_alert=True)
            return
        groups = await list_known_groups(session)
        selected = {ln.group_chat_id for ln in (topic.chats or [])}
        title = topic.title
    empty_hint = (
        ""
        if selected
        else "\n\n<i>Отметь группы или перейди к людям</i>"
    )
    await safe_edit_text(
        callback.message,
        f"{ui.b('Группы')}\n{ui.esc(title)}\n"
        "Отметь галочкой." + empty_hint,
        reply_markup=admin_article_chats_kb(topic_id, groups, selected),
    )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^adm:article:cg:\d+:\d+$"))
async def adm_article_chat_toggle(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")
    topic_id = int(parts[3])
    gid = int(parts[4])
    from app.keyboards import admin_article_chats_kb
    from app.services.articles import get_topic, toggle_topic_chat
    from app.services.group_chats import list_known_groups

    async with SessionLocal() as session:
        topic = await get_topic(session, topic_id)
        if not topic:
            await callback.answer("Нет темы", show_alert=True)
            return
        topic = await toggle_topic_chat(session, topic, gid)
        await session.commit()
        groups = await list_known_groups(session)
        selected = {ln.group_chat_id for ln in (topic.chats or [])}
        title = topic.title
    empty_hint = (
        ""
        if selected
        else "\n\n<i>Отметь группы или перейди к людям</i>"
    )
    await safe_edit_text(
        callback.message,
        f"{ui.b('Группы')}\n{ui.esc(title)}\n"
        "Отметь галочкой." + empty_hint,
        reply_markup=admin_article_chats_kb(topic_id, groups, selected),
    )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^adm:article:users:\d+$"))
async def adm_article_users(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    topic_id = int(callback.data.split(":")[-1])
    from app.keyboards import admin_article_users_kb
    from app.services.articles import get_topic, list_article_users

    async with SessionLocal() as session:
        topic = await get_topic(session, topic_id)
        if not topic:
            await callback.answer("Нет темы", show_alert=True)
            return
        users = await list_article_users(session)
        selected = {ln.user_id for ln in (topic.users or [])}
        title = topic.title
    empty_hint = (
        ""
        if selected
        else "\n\n<i>Отметь людей или перейди к группам</i>"
    )
    await safe_edit_text(
        callback.message,
        f"{ui.b('Люди (личка)')}\n{ui.esc(title)}\n"
        "Статья уйдёт в личный чат с ботом." + empty_hint,
        reply_markup=admin_article_users_kb(topic_id, users, selected),
    )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^adm:article:cu:\d+:\d+$"))
async def adm_article_user_toggle(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")
    topic_id = int(parts[3])
    uid = int(parts[4])
    from app.keyboards import admin_article_users_kb
    from app.services.articles import get_topic, list_article_users, toggle_topic_user

    async with SessionLocal() as session:
        topic = await get_topic(session, topic_id)
        if not topic:
            await callback.answer("Нет темы", show_alert=True)
            return
        topic = await toggle_topic_user(session, topic, uid)
        await session.commit()
        users = await list_article_users(session)
        selected = {ln.user_id for ln in (topic.users or [])}
        title = topic.title
    empty_hint = (
        ""
        if selected
        else "\n\n<i>Отметь людей или перейди к группам</i>"
    )
    await safe_edit_text(
        callback.message,
        f"{ui.b('Люди (личка)')}\n{ui.esc(title)}\n"
        "Статья уйдёт в личный чат с ботом." + empty_hint,
        reply_markup=admin_article_users_kb(topic_id, users, selected),
    )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^adm:article:force:\d+$"))
async def adm_article_force(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    topic_id = int(callback.data.split(":")[-1])
    from app.keyboards import admin_bcast_article_targets_kb
    from app.services.articles import get_topic, topic_schedule_label

    async with SessionLocal() as session:
        topic = await get_topic(session, topic_id)
        if not topic:
            await callback.answer("Нет темы", show_alert=True)
            return
        groups = [
            ln.group_chat
            for ln in (topic.chats or [])
            if ln.group_chat is not None and ln.group_chat.active
        ]
        users = [
            ln.user
            for ln in (topic.users or [])
            if ln.user is not None and ln.user.onboarding_done
        ]
        title = topic.title
        sched = topic_schedule_label(topic)
    await safe_edit_text(
        callback.message,
        f"{ui.b('Форс · статья')}\n{ui.esc(title)} · {ui.esc(sched)}\n\n"
        "<i>Куда отправить?</i>\n"
        "«Мне в личку» — только превью, статус не меняет.",
        reply_markup=admin_bcast_article_targets_kb(topic_id, groups, users),
    )
    await callback.answer()

@router.callback_query(F.data.regexp(r"^adm:article:\d+$"))
async def adm_article_detail(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    topic_id = int(callback.data.split(":")[-1])
    await _render_article_detail(callback, topic_id)
    await callback.answer()


def _soft_ask_list_text(asks) -> str:
    return (
        f"{ui.BTN_ADM_NN_SOFT_ASK}\n\n"
        "Одноразовый ненавязчивый CTA в личных ответах ИИ "
        "(session / week / month / exercise / chat / live_set).\n"
        "После успешного ответа пользователю запрос для него больше не подмешивается.\n"
        "В общие чаты не уходит."
    )


async def _render_soft_asks_list(callback: CallbackQuery) -> None:
    from app.keyboards import admin_soft_asks_kb
    from app.services.coach_soft_ask import list_soft_asks

    async with SessionLocal() as session:
        asks = await list_soft_asks(session)
        items = [(a.id, a.title, bool(a.active)) for a in asks]
    await safe_edit_text(
        callback.message,
        _soft_ask_list_text(asks),
        reply_markup=admin_soft_asks_kb(items),
    )


@router.callback_query(F.data == "adm:softasks")
async def adm_soft_asks(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await _render_soft_asks_list(callback)
    await callback.answer()


@router.callback_query(F.data == "adm:softask:new")
async def adm_soft_ask_new(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(AdminSG.soft_ask_title)
    await callback.message.answer(
        "Короткое название для админки (например: «Лог → Подробно»):"
    )
    await callback.answer()


@router.message(AdminSG.soft_ask_title)
async def adm_soft_ask_title(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _full_admin(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    title = (message.text or "").strip()
    if len(title) < 2:
        await message.answer("Слишком коротко.")
        return
    await state.update_data(soft_ask_title=title[:80])
    await state.set_state(AdminSG.soft_ask_instruction)
    await message.answer(
        "Текст для модели — что вплести в ответ (не мета, а суть действия).\n"
        "Пример: «Мягко попроси включить в профиле детализацию лога «Подробно»: "
        "так советы по подходам и RPE будут точнее. Не дави.»"
    )


@router.message(AdminSG.soft_ask_instruction)
async def adm_soft_ask_instruction(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _full_admin(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    instruction = (message.text or "").strip()
    if len(instruction) < 8:
        await message.answer("Нужна нормальная инструкция для модели.")
        return
    await state.update_data(soft_ask_instruction=instruction[:1200])
    await state.set_state(AdminSG.soft_ask_audience)
    from app.keyboards import admin_soft_ask_audience_kb

    await message.answer(
        "Кому показывать (один раз на человека):",
        reply_markup=admin_soft_ask_audience_kb(),
    )


@router.callback_query(F.data.startswith("adm:softask:aud:"))
async def adm_soft_ask_audience(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    audience = callback.data.split(":")[-1]
    data = await state.get_data()
    title = (data.get("soft_ask_title") or "").strip()
    instruction = (data.get("soft_ask_instruction") or "").strip()
    if not title or not instruction:
        await state.clear()
        await callback.answer("Сессия сброшена — начни заново", show_alert=True)
        return
    from app.services.coach_soft_ask import AUDIENCE_LABELS, create_soft_ask

    async with SessionLocal() as session:
        ask = await create_soft_ask(
            session, title=title, instruction=instruction, audience=audience
        )
        ask_id = ask.id
    await state.clear()
    await callback.message.answer(
        f"Создан запрос #{ask_id}\n"
        f"Аудитория: {AUDIENCE_LABELS.get(audience, audience)}\n"
        "Активен — подмешается в следующий личный ответ ИИ подходящему пользователю."
    )
    await _render_soft_asks_list(callback)
    await callback.answer("Создано")


def _format_soft_ask_detail(ask, stats: dict) -> str:
    from app.services.coach_soft_ask import AUDIENCE_LABELS

    status = "активен" if ask.active else "выключен"
    aud = AUDIENCE_LABELS.get(ask.audience, ask.audience)
    instr = ask.instruction or ""
    if len(instr) > 900:
        instr = instr[:897] + "…"
    return (
        f"{ui.BTN_ADM_NN_SOFT_ASK} #{ask.id}\n"
        f"{ui.b(ask.title)}\n"
        f"Статус: {status}\n"
        f"Аудитория: {aud}\n"
        f"Увидели: {stats['seen']} / подходящих {stats['eligible']} "
        f"(ещё {stats['pending']})\n\n"
        f"{ui.b('Как сформулировано для модели')}:\n{ui.esc(instr)}"
    )


@router.callback_query(F.data.startswith("adm:softask:tog:"))
async def adm_soft_ask_toggle(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    try:
        ask_id = int(callback.data.split(":")[-1])
    except ValueError:
        await callback.answer("?")
        return
    from app.keyboards import admin_soft_ask_detail_kb
    from app.services.coach_soft_ask import (
        get_soft_ask,
        set_soft_ask_active,
        soft_ask_stats,
    )

    async with SessionLocal() as session:
        ask = await get_soft_ask(session, ask_id)
        if ask is None:
            await callback.answer("Нет", show_alert=True)
            return
        ask = await set_soft_ask_active(session, ask_id, not bool(ask.active))
        stats = await soft_ask_stats(session, ask)
    await safe_edit_text(
        callback.message,
        _format_soft_ask_detail(ask, stats),
        reply_markup=admin_soft_ask_detail_kb(ask_id, active=bool(ask.active)),
    )
    await callback.answer("Сохранено")


@router.callback_query(F.data.startswith("adm:softask:seen:"))
async def adm_soft_ask_seen(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    try:
        ask_id = int(callback.data.split(":")[-1])
    except ValueError:
        await callback.answer("?")
        return
    from app.keyboards import admin_soft_ask_detail_kb
    from app.services.coach_soft_ask import get_soft_ask, list_soft_ask_seen_rows

    async with SessionLocal() as session:
        ask = await get_soft_ask(session, ask_id)
        if ask is None:
            await callback.answer("Нет", show_alert=True)
            return
        rows = await list_soft_ask_seen_rows(session, ask_id)
        active = bool(ask.active)
    lines = [f"👁 Увидели #{ask_id} ({len(rows)}):\n"]
    if not rows:
        lines.append("Пока никто.")
    for row in rows:
        u = row.user
        who = (u.short_code if u else "?") or "?"
        name = (u.display_name if u else "") or ""
        when = ui.format_user_datetime(row.created_at)
        kind = row.kind or "?"
        lines.append(f"· {who} {name} · {kind} · {when}")
        if row.reply_excerpt:
            ex = row.reply_excerpt.replace("\n", " ")
            if len(ex) > 160:
                ex = ex[:157] + "…"
            lines.append(f"  → {ex}")
    text = "\n".join(lines)
    if len(text) > 3800:
        text = text[:3790] + "…"
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=admin_soft_ask_detail_kb(ask_id, active=active),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:softask:pend:"))
async def adm_soft_ask_pending(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    try:
        ask_id = int(callback.data.split(":")[-1])
    except ValueError:
        await callback.answer("?")
        return
    from app.keyboards import admin_soft_ask_detail_kb
    from app.services.coach_soft_ask import get_soft_ask, soft_ask_stats

    async with SessionLocal() as session:
        ask = await get_soft_ask(session, ask_id)
        if ask is None:
            await callback.answer("Нет", show_alert=True)
            return
        stats = await soft_ask_stats(session, ask)
        active = bool(ask.active)
    pending = stats.get("pending_users") or []
    lines = [
        f"⏳ Ещё не видели #{ask_id} "
        f"({stats['pending']} из {stats['eligible']}):\n"
    ]
    if not pending:
        lines.append("Все подходящие уже увидели (или аудитория пуста).")
    for u in pending:
        lines.append(f"· {u.short_code or '?'} {u.display_name or ''}")
    text = "\n".join(lines)
    if len(text) > 3800:
        text = text[:3790] + "…"
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=admin_soft_ask_detail_kb(ask_id, active=active),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:softask:"))
async def adm_soft_ask_detail(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    # Skip nested actions handled above
    if callback.data.startswith(
        ("adm:softask:tog:", "adm:softask:seen:", "adm:softask:pend:", "adm:softask:aud:", "adm:softask:new")
    ):
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    try:
        ask_id = int(callback.data.split(":")[-1])
    except ValueError:
        await callback.answer("?")
        return
    from app.keyboards import admin_soft_ask_detail_kb
    from app.services.coach_soft_ask import get_soft_ask, soft_ask_stats

    async with SessionLocal() as session:
        ask = await get_soft_ask(session, ask_id)
        if ask is None:
            await callback.answer("Нет", show_alert=True)
            return
        stats = await soft_ask_stats(session, ask)
    await safe_edit_text(
        callback.message,
        _format_soft_ask_detail(ask, stats),
        reply_markup=admin_soft_ask_detail_kb(ask_id, active=bool(ask.active)),
    )
    await callback.answer()


def _nn_prompt_catalog_idx(data: str, *, expect_data: bool = False) -> int | None:
    """Parse adm:nnprompt:{idx} or adm:nnprompt:data:{idx}."""
    parts = data.split(":")
    if expect_data:
        if len(parts) != 4 or parts[2] != "data":
            return None
        raw = parts[3]
    else:
        if len(parts) != 3 or parts[2] == "data":
            return None
        raw = parts[2]
    try:
        return int(raw)
    except ValueError:
        return None


@router.callback_query(F.data.startswith("adm:nnprompt:data:"))
async def adm_nn_prompt_data(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    idx = _nn_prompt_catalog_idx(callback.data, expect_data=True)
    if idx is None:
        await callback.answer("?")
        return
    from app.keyboards import admin_nn_prompt_data_kb
    from app.services.coach_prompts import (
        catalog_kind,
        list_prompt_catalog,
        payload_full_doc_for,
    )

    catalog = list_prompt_catalog()
    if idx < 0 or idx >= len(catalog):
        await callback.answer("Нет такого", show_alert=True)
        return
    key, title, _seed = catalog[idx]
    kind = catalog_kind(key)
    doc = payload_full_doc_for(kind)
    header = (
        f"{ui.BTN_ADM_NN_PROMPTS}: {ui.esc(title)}\n"
        f"<code>{ui.esc(key)}</code>\n"
        f"{ui.b('Полные данные в промпт')}\n\n"
    )
    text = ui.pre_chunk(header, doc, max_total=4090)
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=admin_nn_prompt_data_kb(idx),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:nnprompt:"))
async def adm_nn_prompt_view(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    # Skip adm:nnprompt:data:* (handled above) — keep filter for registration order safety
    if callback.data.startswith("adm:nnprompt:data:"):
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    idx = _nn_prompt_catalog_idx(callback.data)
    if idx is None:
        await callback.answer("?")
        return
    from app.keyboards import admin_nn_prompt_view_kb
    from app.services.coach_prompts import (
        catalog_kind,
        list_prompt_catalog,
        payload_brief_for,
        resolve_system_prompt,
        resolve_task_prompt,
    )

    catalog = list_prompt_catalog()
    if idx < 0 or idx >= len(catalog):
        await callback.answer("Нет такого", show_alert=True)
        return
    key, title, seed = catalog[idx]
    async with SessionLocal() as session:
        if key in {"prompt_core_rules", "prompt_system_bender"}:
            from app.services.coach_prompts import resolve_core_rules

            body = await resolve_core_rules(session)
        elif key == "prompt_system_program_review":
            from app.services.coach_prompts import _resolve_system_prompt_base

            body = await _resolve_system_prompt_base("program_review", session)
        elif key.startswith("prompt_task_"):
            kind = key[len("prompt_task_") :]
            body = await resolve_task_prompt(kind, session)
        else:
            body = seed
    kind = catalog_kind(key)
    brief = payload_brief_for(kind)
    header = (
        f"{ui.BTN_ADM_NN_PROMPTS}: {ui.esc(title)}\n"
        f"<code>{ui.esc(key)}</code>\n\n"
        f"{ui.b('📦 Данные')}\n{ui.esc(brief)}\n\n"
        f"{ui.b('Промпт')}\n"
    )
    text = ui.pre_chunk(header, body, max_total=4090)
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=admin_nn_prompt_view_kb(idx),
    )
    await callback.answer()


def _format_nn_log_card(row: dict) -> str:
    when = ui.format_user_datetime(row.get("finished_at"))
    toks = int(row.get("prompt_tokens") or 0) + int(row.get("output_tokens") or 0)
    pin = int(row.get("prompt_tokens") or 0)
    pout = int(row.get("output_tokens") or 0)
    qcost = int(row.get("quota_cost") or 0)
    who = row.get("user_label") or (
        f"id={row.get('user_id')}" if row.get("user_id") else "?"
    )
    kind = row.get("kind") or "?"
    provider = row.get("provider") or "?"
    status = str(row.get("status") or "?")
    dur = row.get("duration_sec", 0)
    status_mark = "✅" if status == "ok" else "⚠️"
    req = row.get("request_text") or ""
    resp = row.get("response_text") or ""

    lid = row.get("id")
    parts: list[str] = [
        f"{ui.b(f'{ui.BTN_ADM_NN_LOGS} · #{lid}')}",
        "",
        ui.card(
            "\n".join(
                [
                    f"📅 {ui.esc(when)}",
                    f"🔌 {ui.esc(provider)} · <code>{ui.esc(kind)}</code>",
                    f"{status_mark} {ui.esc(status)} · {ui.esc(dur)}с · {ui.esc(who)}",
                    f"🎟 API: <code>{pin}</code> in + <code>{pout}</code> out"
                    f" = <code>{toks}</code>",
                    f"⏹ finish: <code>{ui.esc(str(row.get('finish_reason') or '—'))}</code>",
                    f"📦 Tokenn: <code>{qcost if qcost else '—'}</code>",
                ]
            )
        ),
    ]
    if row.get("error"):
        parts.append("")
        parts.append(f"❗️ {ui.b('Ошибка')}")
        parts.append(ui.card(ui.esc(str(row["error"])[:280])))

    if kind == "chat" and req:
        from app.services.chat_tail import format_chat_log_preview_html

        preview = format_chat_log_preview_html(req)
        if preview:
            parts.append("")
            parts.append(preview)

    parts.append("")
    size_lines = [
        f"📤 Отправлено: <code>{len(req)}</code> симв."
        if req
        else "📤 Отправлено: нет записи",
        f"📥 Ответ: <code>{len(resp)}</code> симв." if resp else "📥 Ответ: нет записи",
    ]
    parts.append(ui.card("\n".join(size_lines)))
    parts.append("")
    parts.append("<i>Кнопки ниже — полный текст страницами.</i>")
    return "\n".join(parts)


@router.callback_query(F.data.startswith("adm:agruns:"))
async def adm_agent_runs(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.db.session import SessionLocal
    from app.keyboards import admin_agent_runs_kb
    from app.services.agent_runs import list_agent_runs

    try:
        page = int(callback.data.split(":")[-1])
    except ValueError:
        page = 0
    page = max(0, page)
    page_size = 10
    async with SessionLocal() as session:
        items, total = await list_agent_runs(
            session, offset=page * page_size, limit=page_size
        )
    text = (
        f"{ui.BTN_ADM_AGENT_RUNS}\n"
        f"Всего: {total}. Нажми ход — цепочка tools."
    )
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=admin_agent_runs_kb(
            items, page=page, total=total, page_size=page_size
        ),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:agruni:"))
async def adm_agent_run_detail(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")
    try:
        run_id = int(parts[2])
        page = int(parts[3]) if len(parts) > 3 else 0
    except (ValueError, IndexError):
        await callback.answer("Битый id", show_alert=True)
        return
    from app.db.session import SessionLocal
    from app.keyboards import admin_agent_run_detail_kb
    from app.services.agent.self_feedback import feedback_for_run
    from app.services.agent_runs import format_agent_run_card, get_agent_run

    async with SessionLocal() as session:
        row = await get_agent_run(session, run_id)
        notes = await feedback_for_run(session, run_id) if row else []
        text = format_agent_run_card(row, feedback=notes) if row else ""
    if not row:
        await callback.answer("Не найдено", show_alert=True)
        return
    try:
        await safe_edit_text(
            callback.message,
            text,
            reply_markup=admin_agent_run_detail_kb(run_id, page),
        )
    except Exception:
        # Fallback: send as new message if edit fails (too long / identical)
        try:
            await callback.message.answer(
                text[:3500],
                reply_markup=admin_agent_run_detail_kb(run_id, page),
            )
        except Exception:
            await callback.answer("Карточка слишком длинная", show_alert=True)
            return
    await callback.answer()


def _agfb_codes(data: str, *, detail: bool = False) -> tuple[int, str, str]:
    parts = (data or "").split(":")
    # list:    adm:agfb:{page}:{kind}:{sev}
    # detail:  adm:agfbi:{run}:{page}:{kind}:{sev}
    try:
        if detail:
            page = int(parts[3]) if len(parts) > 3 else 0
            kind = parts[4] if len(parts) > 4 else "all"
            sev = parts[5] if len(parts) > 5 else "all"
        else:
            page = int(parts[2]) if len(parts) > 2 else 0
            kind = parts[3] if len(parts) > 3 else "all"
            sev = parts[4] if len(parts) > 4 else "all"
    except ValueError:
        return 0, "all", "all"
    return max(0, page), kind, sev


@router.callback_query(F.data.startswith("adm:agfb:"))
async def adm_agent_feedback(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.db.session import SessionLocal
    from app.keyboards import admin_agent_feedback_kb
    from app.services.agent.self_feedback import (
        feedback_counts,
        feedback_for_runs,
        format_feedback_list,
        list_feedback_runs,
        resolve_filter,
    )

    page, kind_code, sev_code = _agfb_codes(callback.data)
    kind_code, sev_code, kind, severity = resolve_filter(kind_code, sev_code)
    page_size = 6
    async with SessionLocal() as session:
        items, total = await list_feedback_runs(
            session,
            kind=kind,
            severity=severity,
            offset=page * page_size,
            limit=page_size,
        )
        grouped = await feedback_for_runs(session, [int(row.id) for row in items])
    await safe_edit_text(
        callback.message,
        format_feedback_list(
            items,
            grouped,
            total=total,
            page=page,
            page_size=page_size,
            kind_code=kind_code,
            sev_code=sev_code,
        ),
        reply_markup=admin_agent_feedback_kb(
            items,
            page=page,
            total=total,
            page_size=page_size,
            kind_code=kind_code,
            sev_code=sev_code,
            counts=feedback_counts(grouped, kind=kind, severity=severity),
        ),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:agfbi:"))
async def adm_agent_feedback_detail(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")
    try:
        run_id = int(parts[2])
        page = int(parts[3]) if len(parts) > 3 else 0
        chunk = int(parts[6]) if len(parts) > 6 else 0
    except (ValueError, IndexError):
        await callback.answer("Битый id", show_alert=True)
        return
    kind_code = parts[4] if len(parts) > 4 else "all"
    sev_code = parts[5] if len(parts) > 5 else "all"
    from app.services.agent.self_feedback import resolve_filter

    kind_code, sev_code, _kind, _sev = resolve_filter(kind_code, sev_code)
    from app.db.session import SessionLocal
    from app.keyboards import admin_agent_feedback_detail_kb
    from app.services.agent.self_feedback import (
        feedback_for_run,
        format_feedback_detail_pages,
    )
    from app.services.agent_runs import get_agent_run

    async with SessionLocal() as session:
        row = await get_agent_run(session, run_id)
        notes = await feedback_for_run(session, run_id) if row else []
        pages = format_feedback_detail_pages(row, notes) if row else []
    if not row:
        await callback.answer("Не найдено", show_alert=True)
        return
    if not pages:
        pages = ["<i>Пусто.</i>"]
    chunk = max(0, min(chunk, len(pages) - 1))
    await safe_edit_text(
        callback.message,
        pages[chunk],
        reply_markup=admin_agent_feedback_detail_kb(
            run_id,
            page,
            kind_code,
            sev_code,
            chunk=chunk,
            chunks=len(pages),
        ),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:agfba:"))
async def adm_agent_feedback_aggregate(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    kind_code = callback.data.split(":")[-1] or "all"
    from app.services.agent.self_feedback import resolve_filter

    kind_code, _sev_code, kind, _severity = resolve_filter(kind_code, "all")
    from app.db.session import SessionLocal
    from app.keyboards import admin_agent_feedback_agg_kb
    from app.services.agent.self_feedback import aggregate_feedback, format_feedback_aggregate

    async with SessionLocal() as session:
        groups, scanned = await aggregate_feedback(session, kind=kind)
    await safe_edit_text(
        callback.message,
        format_feedback_aggregate(groups, scanned=scanned, kind_code=kind_code),
        reply_markup=admin_agent_feedback_agg_kb(kind_code),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:agfbd:"))
async def adm_agent_feedback_digest(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    window = "week" if callback.data.endswith(":week") else "day"
    hours = 24 * 7 if window == "week" else 24
    label = "7 дней" if window == "week" else "сутки"
    from app.db.session import SessionLocal
    from app.keyboards import admin_agent_feedback_digest_kb
    from app.services.agent.self_feedback import format_feedback_digest, recent_feedback

    async with SessionLocal() as session:
        items = await recent_feedback(session, hours=hours)
    text = format_feedback_digest(items, period_label=label)
    if not text:
        text = f"<b>Заметки · {label}</b>\n<i>Новых нет.</i>"
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=admin_agent_feedback_digest_kb(),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:nnlogs:"))
async def adm_nn_logs(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.db.session import SessionLocal
    from app.keyboards import admin_nn_logs_kb
    from app.services.coach_usage import list_usage_logs

    try:
        page = int(callback.data.split(":")[-1])
    except ValueError:
        page = 0
    page = max(0, page)
    async with SessionLocal() as session:
        items, total = await list_usage_logs(
            session, offset=page * _NN_LOG_PAGE, limit=_NN_LOG_PAGE
        )
    text = (
        f"{ui.BTN_ADM_NN_LOGS}\n"
        f"Всего: {total}. Нажми запрос — карточка + текст."
    )
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=admin_nn_logs_kb(
            items, page=page, total=total, page_size=_NN_LOG_PAGE
        ),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:nnlog:"))
async def adm_nn_log_detail(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    # adm:nnlog:{id}:{page} — not adm:nnlogs / adm:nnlogv
    parts = callback.data.split(":")
    if len(parts) < 3 or parts[1] != "nnlog":
        return
    try:
        log_id = int(parts[2])
        page = int(parts[3]) if len(parts) > 3 else 0
    except ValueError:
        await callback.answer("Битый id", show_alert=True)
        return
    from app.db.session import SessionLocal
    from app.keyboards import admin_nn_log_detail_kb
    from app.services.coach_usage import get_usage_log

    async with SessionLocal() as session:
        row = await get_usage_log(session, log_id)
    if not row:
        await callback.answer("Не найдено", show_alert=True)
        return
    await safe_edit_text(
        callback.message,
        _format_nn_log_card(row),
        reply_markup=admin_nn_log_detail_kb(log_id, page),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:nnlogv:"))
async def adm_nn_log_view(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    # adm:nnlogv:{id}:{req|resp}:{chunk}:{page}
    parts = callback.data.split(":")
    if len(parts) < 5:
        await callback.answer("Битые данные", show_alert=True)
        return
    try:
        log_id = int(parts[2])
        which = parts[3]
        chunk = int(parts[4])
        page = int(parts[5]) if len(parts) > 5 else 0
    except ValueError:
        await callback.answer("Битые данные", show_alert=True)
        return
    if which not in {"req", "resp"}:
        await callback.answer("?", show_alert=True)
        return
    from app.db.session import SessionLocal
    from app.keyboards import admin_nn_log_chunk_kb
    from app.services.coach_usage import get_usage_log

    async with SessionLocal() as session:
        row = await get_usage_log(session, log_id)
    if not row:
        await callback.answer("Не найдено", show_alert=True)
        return
    body = row.get("request_text") if which == "req" else row.get("response_text")
    body = body or "—"
    title = "📤 Отправлено" if which == "req" else "📥 Ответ"
    total_chunks = max(1, (len(body) + _NN_CHUNK - 1) // _NN_CHUNK)
    chunk = max(0, min(chunk, total_chunks - 1))
    piece = body[chunk * _NN_CHUNK : (chunk + 1) * _NN_CHUNK]
    header = f"{title} · #{log_id} · {chunk + 1}/{total_chunks}\n\n"
    text = ui.pre_chunk(header, piece)
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=admin_nn_log_chunk_kb(
            log_id,
            which,
            chunk,
            page,
            has_prev=chunk > 0,
            has_next=chunk + 1 < total_chunks,
        ),
    )
    await callback.answer()


async def _render_nn_load_message(message: Message, *, edit: bool = True) -> None:
    from aiogram.exceptions import TelegramBadRequest

    from app.keyboards import admin_nn_load_kb
    from app.services.nn_client import fetch_nn_load, invalidate_status_cache
    from app.services.plan_calibration import get_calibration_sessions

    invalidate_status_cache()
    async with SessionLocal() as session:
        calib_n = await get_calibration_sessions(session)
    data = await fetch_nn_load()
    text = _format_nn_load(data)
    providers = (data or {}).get("providers") or []
    coach_on = bool((data or {}).get("coach_enabled", True))
    kb = admin_nn_load_kb(
        providers=providers,
        coach_enabled=coach_on,
        calibration_sessions=calib_n,
    )
    if edit:
        try:
            await message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            await message.answer(text, reply_markup=kb)
    else:
        await message.answer(text, reply_markup=kb)


async def _render_tokenn_key_menu(message: Message, *, edit: bool = True) -> None:
    from app.keyboards import admin_tokenn_key_kb
    from app.services.llm_providers import (
        effective_tokenn_api_key,
        mask_api_key,
        reload_tokenn_api_key_cache,
        tokenn_key_pool,
        tokenn_key_source,
        tokenn_keys_snapshot,
    )
    from app.services.openai_llm import fetch_remain_quota
    from app.config import get_settings

    async with SessionLocal() as session:
        await reload_tokenn_api_key_cache(session)
    entries = tokenn_keys_snapshot()
    active_mask = mask_api_key(effective_tokenn_api_key())
    src = tokenn_key_source()
    pool_n = len(tokenn_key_pool())
    lines = [
        f"{ui.b('Ключи Tokenn')} · пул {pool_n}",
        f"Активный: <code>{ui.esc(active_mask)}</code> ({ui.esc(src)})",
        "",
        "При нулевой квоте бот сам переключается на другой ключ пула.",
        "",
    ]
    settings = get_settings()
    base = (settings.tokenn_base_url or "https://api.tokenn.pro/v1").rstrip("/")
    # Show remain for each pool key (best-effort)
    from app.services.llm_providers import tokenn_key_pool as _pool

    for k in _pool():
        remain_s = "?"
        try:
            rem = await fetch_remain_quota(api_key=k, base_url=base, timeout=4.0)
            if rem is not None:
                remain_s = f"{rem:,}".replace(",", " ")
        except Exception:
            pass
        mark = "●" if k == effective_tokenn_api_key() else "○"
        lines.append(
            f"{mark} <code>{ui.esc(mask_api_key(k))}</code> · remain <code>{remain_s}</code>"
        )
    has_db = any(e.get("removable") for e in entries)
    kb = admin_tokenn_key_kb(entries=entries, has_db_keys=has_db)
    text = "\n".join(lines)
    if edit:
        await safe_edit_text(message, text, reply_markup=kb)
    else:
        await message.answer(text, reply_markup=kb)


@router.callback_query(F.data == "adm:nntokennkey")
async def adm_nn_tokenn_key_menu(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await _render_tokenn_key_menu(callback.message, edit=True)
    await callback.answer()


@router.callback_query(F.data == "adm:nntokennkey:set")
async def adm_nn_tokenn_key_ask(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(AdminSG.set_tokenn_key)
    await callback.message.answer(
        "Пришли Tokenn API key одним сообщением — добавится в пул и станет активным.\n"
        "Или /cancel — отмена."
    )
    await callback.answer()


@router.callback_query(F.data == "adm:nntokennkey:clear")
async def adm_nn_tokenn_key_clear(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    from app.services.llm_providers import set_tokenn_api_key

    async with SessionLocal() as session:
        await set_tokenn_api_key(session, None)
    await _render_tokenn_key_menu(callback.message, edit=True)
    await callback.answer("DB-ключи очищены")


@router.callback_query(F.data.startswith("adm:nntokennkey:act:"))
async def adm_nn_tokenn_key_activate(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    fp = callback.data.split(":", 3)[-1]
    from app.services.llm_providers import set_active_tokenn_key, tokenn_key_pool, tokenn_key_fp

    pool = tokenn_key_pool()
    match = next((k for k in pool if tokenn_key_fp(k) == fp), None)
    if not match:
        await callback.answer("Ключ не в пуле", show_alert=True)
        return
    async with SessionLocal() as session:
        await set_active_tokenn_key(session, match)
    await _render_tokenn_key_menu(callback.message, edit=True)
    await callback.answer("Активный ключ обновлён")


@router.callback_query(F.data.startswith("adm:nntokennkey:del:"))
async def adm_nn_tokenn_key_delete(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    fp = callback.data.split(":", 3)[-1]
    from app.services.llm_providers import remove_tokenn_api_key

    async with SessionLocal() as session:
        await remove_tokenn_api_key(session, fp)
    await _render_tokenn_key_menu(callback.message, edit=True)
    await callback.answer("Удалено из пула")


@router.message(AdminSG.set_tokenn_key)
async def adm_nn_tokenn_key_typed(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _full_admin(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    raw = (message.text or "").strip()
    if raw in {"/cancel", "отмена", "Отмена"}:
        await state.clear()
        await message.answer("Отменено.")
        return
    if len(raw) < 16 or " " in raw:
        await message.answer("Не похоже на API key. Пришли ключ целиком или /cancel.")
        return
    from app.services.llm_providers import add_tokenn_api_key, mask_api_key

    async with SessionLocal() as session:
        await add_tokenn_api_key(session, raw, make_active=True)
    await state.clear()
    await message.answer(
        f"Tokenn key в пуле (активный): <code>{ui.esc(mask_api_key(raw))}</code>"
    )
    await _render_tokenn_key_menu(message, edit=False)


async def _render_tokenn_opts_menu(
    message: Message, *, edit: bool = True, page: int = 0, force_models: bool = False
) -> None:
    from app.keyboards import admin_tokenn_opts_kb
    from app.services.llm_providers import (
        PROVIDER_TOKENN,
        get_active_provider_id,
        get_tokenn_request_opts,
        list_tokenn_models,
        reload_tokenn_opts_cache,
    )

    async with SessionLocal() as session:
        await reload_tokenn_opts_cache(session)
        active = await get_active_provider_id(session)
    opts = get_tokenn_request_opts()
    models = await list_tokenn_models(force=force_models)
    # Keep current model visible even if /models missed it
    cur = str(opts["model"] or "")
    if cur and cur not in models:
        models = [cur, *models]
    lines = [
        f"{ui.b('Tokenn: модель / web / think')}",
        "",
        f"Провайдер: <code>{ui.esc(active)}</code>"
        + (" ✓" if active == PROVIDER_TOKENN else " — нужен Tokenn"),
        f"Model: <code>{ui.esc(cur)}</code>",
        f"Web: <b>{'ON' if opts['web'] else 'OFF'}</b>",
        f"Thinking: <code>{ui.esc(str(opts['thinking']))}</code>",
        "",
        "high → суффикс <code>think_hard</code>, x-high → <code>ultrathink</code>.",
        "low/off шлюз не принимает: нет текстовой команды и нет проверенного поля запроса.",
        "gemini-3.7-flash не выключает thinking (пол модели — low, пол шлюза — medium).",
        "Чат-коуч всегда шлёт medium, без суффикса.",
        f"Доступных (probe OK): <b>{len(models)}</b> · 🔄 перепроверяет.",
    ]
    kb = admin_tokenn_opts_kb(
        models=models,
        current_model=cur,
        web=bool(opts["web"]),
        thinking=str(opts["thinking"]),
        page=page,
    )
    text = "\n".join(lines)
    if edit:
        await safe_edit_text(message, text, reply_markup=kb)
    else:
        await message.answer(text, reply_markup=kb)


@router.callback_query(F.data == "adm:nntokennopts")
async def adm_nn_tokenn_opts_menu(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await _render_tokenn_opts_menu(callback.message, edit=True, page=0)
    await callback.answer()


@router.callback_query(F.data == "adm:nntokennopts:refresh")
async def adm_nn_tokenn_opts_refresh(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await callback.answer("Проверяю модели…")
    await _render_tokenn_opts_menu(
        callback.message, edit=True, page=0, force_models=True
    )


@router.callback_query(F.data.startswith("adm:nntokennopts:p:"))
async def adm_nn_tokenn_opts_page(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    try:
        page = int(callback.data.rsplit(":", 1)[-1])
    except ValueError:
        page = 0
    await _render_tokenn_opts_menu(callback.message, edit=True, page=page)
    await callback.answer()


@router.callback_query(F.data.startswith("adm:nntokennopts:m:"))
async def adm_nn_tokenn_opts_pick_model(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.services.llm_providers import list_tokenn_models, set_tokenn_model

    try:
        idx = int(callback.data.rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("bad idx", show_alert=True)
        return
    models = await list_tokenn_models()
    opts_cur = None
    from app.services.llm_providers import get_tokenn_request_opts

    opts_cur = get_tokenn_request_opts()
    cur = str(opts_cur.get("model") or "")
    if cur and cur not in models:
        models = [cur, *models]
    if idx < 0 or idx >= len(models):
        await callback.answer("Модель не найдена — обнови список", show_alert=True)
        return
    mid = models[idx]
    async with SessionLocal() as session:
        await set_tokenn_model(session, mid)
    page = idx // 8
    await _render_tokenn_opts_menu(callback.message, edit=True, page=page)
    await callback.answer(f"Model → {mid[:40]}")


@router.callback_query(F.data == "adm:nntokennopts:web")
async def adm_nn_tokenn_opts_web(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.services.llm_providers import get_tokenn_request_opts, set_tokenn_web

    cur = bool(get_tokenn_request_opts().get("web"))
    async with SessionLocal() as session:
        await set_tokenn_web(session, not cur)
    await _render_tokenn_opts_menu(callback.message, edit=True)
    await callback.answer("Web " + ("ON" if not cur else "OFF"))


@router.callback_query(F.data.startswith("adm:nntokennopts:th:"))
async def adm_nn_tokenn_opts_thinking(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.services.llm_providers import set_tokenn_thinking

    level = callback.data.rsplit(":", 1)[-1]
    async with SessionLocal() as session:
        await set_tokenn_thinking(session, level)
    await _render_tokenn_opts_menu(callback.message, edit=True)
    await callback.answer(f"Thinking → {level}")


@router.callback_query(F.data == "adm:nntokennopts:clearmodel")
async def adm_nn_tokenn_opts_clear_model(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.services.llm_providers import set_tokenn_model

    async with SessionLocal() as session:
        await set_tokenn_model(session, None)
    await _render_tokenn_opts_menu(callback.message, edit=True)
    await callback.answer("Model сброшен на .env")


@router.callback_query(F.data == "adm:nntokennopts:setmodel")
async def adm_nn_tokenn_opts_ask_model(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(AdminSG.set_tokenn_model)
    await callback.message.answer(
        "Пришли id модели одним сообщением (например <code>claude-opus-5</code>).\n"
        "Или /cancel — отмена."
    )
    await callback.answer()


@router.message(AdminSG.set_tokenn_model)
async def adm_nn_tokenn_model_typed(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _full_admin(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    raw = (message.text or "").strip()
    if raw in {"/cancel", "отмена", "Отмена"}:
        await state.clear()
        await message.answer("Отменено.")
        return
    if len(raw) < 2 or " " in raw or len(raw) > 128:
        await message.answer("Не похоже на model id. Пришли одно слово или /cancel.")
        return
    from app.services.llm_providers import set_tokenn_model

    async with SessionLocal() as session:
        await set_tokenn_model(session, raw)
    await state.clear()
    await message.answer(f"Model: <code>{ui.esc(raw)}</code>")
    await _render_tokenn_opts_menu(message, edit=False)


async def _render_persona_list(message: Message, *, edit: bool = True) -> None:
    from app.keyboards import admin_persona_list_kb
    from app.services.personas import (
        get_default_female_slug,
        get_default_slug,
        list_personas,
        persona_usage_counts,
    )

    async with SessionLocal() as session:
        rows = await list_personas(session, include_inactive=True)
        usage = await persona_usage_counts(session)
        d_def = await get_default_slug(session)
        d_fem = await get_default_female_slug(session)
    entries = []
    for r in rows:
        u = usage.get(r.slug) or {}
        entries.append(
            {
                "slug": r.slug,
                "title": r.title,
                "active": r.is_active,
                "users": u.get("users", 0),
                "groups": u.get("groups", 0),
            }
        )
    lines = [
        f"{ui.b('Личности бота')}",
        "★ = дефолт · ♀ = дефолт для Ж",
        "Тон отдельно от фактов/JSON. Builtin нельзя удалить.",
        "",
    ]
    for e in entries:
        mark = "" if e["active"] else " (off)"
        lines.append(
            f"· <b>{ui.esc(e['title'])}</b> <code>{ui.esc(e['slug'])}</code>"
            f"{mark} · u{e['users']}/g{e['groups']}"
        )
    kb = admin_persona_list_kb(
        entries, default_slug=d_def, default_female_slug=d_fem
    )
    text = "\n".join(lines)
    if edit:
        await safe_edit_text(message, text, reply_markup=kb)
    else:
        await message.answer(text, reply_markup=kb)


async def _render_persona_card(message: Message, slug: str, *, edit: bool = True) -> None:
    from app.keyboards import admin_persona_card_kb
    from app.services.personas import (
        get_default_female_slug,
        get_default_slug,
        get_persona_by_slug,
        persona_usage_counts,
    )

    async with SessionLocal() as session:
        row = await get_persona_by_slug(session, slug, active_only=False)
        if row is None:
            await safe_edit_text(message, "Персона не найдена.")
            return
        d_def = await get_default_slug(session)
        d_fem = await get_default_female_slug(session)
        usage = (await persona_usage_counts(session)).get(slug) or {}
    style_preview = (row.style_text or "")[:900]
    text = (
        f"{ui.b(row.title)}\n"
        f"<code>{ui.esc(row.slug)}</code>"
        f"{' · builtin' if row.is_builtin else ''}"
        f"{'' if row.is_active else ' · OFF'}\n"
        f"Юзеры: {usage.get('users', 0)} · группы: {usage.get('groups', 0)}\n\n"
        f"<pre>{ui.esc(style_preview)}</pre>"
    )
    kb = admin_persona_card_kb(
        slug=row.slug,
        is_builtin=bool(row.is_builtin),
        is_active=bool(row.is_active),
        is_default=(row.slug == d_def),
        is_default_female=(row.slug == d_fem),
    )
    if edit:
        await safe_edit_text(message, text, reply_markup=kb)
    else:
        await message.answer(text, reply_markup=kb)


@router.callback_query(F.data == "adm:persona")
async def adm_persona_list(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await _render_persona_list(callback.message, edit=True)
    await callback.answer()


@router.callback_query(F.data.startswith("adm:persona:v:"))
async def adm_persona_view(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    slug = callback.data.rsplit(":", 1)[-1]
    await state.clear()
    await _render_persona_card(callback.message, slug, edit=True)
    await callback.answer()


@router.callback_query(F.data == "adm:persona:new")
async def adm_persona_new(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(AdminSG.persona_create_title)
    await callback.message.answer(
        "Название новой персоны одним сообщением (например Bestie Strict).\n"
        "/cancel — отмена."
    )
    await callback.answer()


@router.message(AdminSG.persona_create_title)
async def adm_persona_create_title(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _full_admin(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    raw = (message.text or "").strip()
    if raw in {"/cancel", "отмена", "Отмена"}:
        await state.clear()
        await message.answer("Отменено.")
        return
    if len(raw) < 2 or len(raw) > 64:
        await message.answer("Слишком коротко/длинно. Ещё раз или /cancel.")
        return
    await state.update_data(persona_title=raw)
    await state.set_state(AdminSG.persona_create_style)
    await message.answer(
        "Теперь пришли текст личности (тон, подколы, табу) одним сообщением.\n"
        "/cancel — отмена."
    )


@router.message(AdminSG.persona_create_style)
async def adm_persona_create_style(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _full_admin(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    raw = (message.text or "").strip()
    if raw in {"/cancel", "отмена", "Отмена"}:
        await state.clear()
        await message.answer("Отменено.")
        return
    if len(raw) < 20:
        await message.answer("Слишком коротко для стиля. Ещё раз или /cancel.")
        return
    data = await state.get_data()
    title = str(data.get("persona_title") or "Персона")
    from app.services.personas import create_persona

    async with SessionLocal() as session:
        row = await create_persona(session, title=title, style_text=raw)
    await state.clear()
    await message.answer(
        f"Создано: <b>{ui.esc(row.title)}</b> <code>{ui.esc(row.slug)}</code>"
    )
    await _render_persona_card(message, row.slug, edit=False)


@router.callback_query(F.data.startswith("adm:persona:edit:"))
async def adm_persona_edit_ask(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    slug = callback.data.rsplit(":", 1)[-1]
    await state.set_state(AdminSG.persona_edit_style)
    await state.update_data(persona_slug=slug)
    await callback.message.answer(
        f"Новый style_text для <code>{ui.esc(slug)}</code> одним сообщением.\n"
        "/cancel — отмена."
    )
    await callback.answer()


@router.message(AdminSG.persona_edit_style)
async def adm_persona_edit_style(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _full_admin(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    raw = (message.text or "").strip()
    if raw in {"/cancel", "отмена", "Отмена"}:
        await state.clear()
        await message.answer("Отменено.")
        return
    data = await state.get_data()
    slug = str(data.get("persona_slug") or "")
    from app.services.personas import update_persona_text

    async with SessionLocal() as session:
        await update_persona_text(session, slug, raw)
    await state.clear()
    await message.answer("Текст обновлён.")
    await _render_persona_card(message, slug, edit=False)


@router.callback_query(F.data.startswith("adm:persona:ren:"))
async def adm_persona_ren_ask(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    slug = callback.data.rsplit(":", 1)[-1]
    await state.set_state(AdminSG.persona_edit_title)
    await state.update_data(persona_slug=slug)
    await callback.message.answer(
        f"Новое название для <code>{ui.esc(slug)}</code>.\n/cancel — отмена."
    )
    await callback.answer()


@router.message(AdminSG.persona_edit_title)
async def adm_persona_edit_title(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _full_admin(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    raw = (message.text or "").strip()
    if raw in {"/cancel", "отмена", "Отмена"}:
        await state.clear()
        await message.answer("Отменено.")
        return
    data = await state.get_data()
    slug = str(data.get("persona_slug") or "")
    from app.services.personas import update_persona_title

    async with SessionLocal() as session:
        await update_persona_title(session, slug, raw)
    await state.clear()
    await message.answer("Название обновлено.")
    await _render_persona_card(message, slug, edit=False)


@router.callback_query(F.data.startswith("adm:persona:def:"))
async def adm_persona_set_default(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    slug = callback.data.rsplit(":", 1)[-1]
    from app.services.personas import set_default_persona

    async with SessionLocal() as session:
        await set_default_persona(session, slug)
    await _render_persona_card(callback.message, slug, edit=True)
    await callback.answer("Дефолт обновлён")


@router.callback_query(F.data.startswith("adm:persona:deff:"))
async def adm_persona_set_default_female(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    slug = callback.data.rsplit(":", 1)[-1]
    from app.services.personas import set_default_female_persona

    async with SessionLocal() as session:
        await set_default_female_persona(session, slug)
    await _render_persona_card(callback.message, slug, edit=True)
    await callback.answer("Дефолт для Ж обновлён")


@router.callback_query(F.data.startswith("adm:persona:off:"))
async def adm_persona_off(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    slug = callback.data.rsplit(":", 1)[-1]
    from app.services.personas import deactivate_persona

    try:
        async with SessionLocal() as session:
            await deactivate_persona(session, slug)
    except ValueError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await _render_persona_list(callback.message, edit=True)
    await callback.answer("Деактивировано")


@router.callback_query(F.data.startswith("adm:persona:test:"))
async def adm_persona_test(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    slug = callback.data.rsplit(":", 1)[-1]
    await callback.answer("Гоню тест…")
    from app.services.coach_prompts import resolve_system_prompt_for
    from app.services.llm_providers import generate_with_provider
    from app.services.personas import get_persona_by_slug, persona_view

    async with SessionLocal() as session:
        row = await get_persona_by_slug(session, slug, active_only=False)
        if row is None:
            await callback.message.answer("Персона не найдена")
            return
        pv = persona_view(row)
        system = await resolve_system_prompt_for("chat", session, persona=pv)
    user_text = (
        "Язык ответа: ru.\nТип разбора: chat.\n"
        "Вопрос пользователя:\nКоротко: как мне относиться к одному прогулу за неделю?\n\n"
        "Задача: ответь 3–5 строк в тоне персоны. Цифры не выдумывай — "
        "прогул один из трёх по плану.\n"
        "Данные (JSON, один раз):\n"
        '{"kind":"chat","user":{"name":"Тест"},'
        '"adherence":{"last_7d":{"scheduled_days":3,"logged_on_schedule":2,'
        '"missed_on_schedule":1}}}'
    )
    _pid, result = await generate_with_provider(
        system=system,
        user_text=user_text,
        history=[],
        max_tokens=400,
    )
    preview = (result.text or result.error or "?").strip()[:1500]
    await callback.message.answer(
        f"Тест <b>{ui.esc(pv.title)}</b> · {result.status}\n\n{ui.esc(preview)}"
    )


async def _render_crew_persona_menu(
    message, crew_id: int, *, edit: bool = True
) -> bool:
    from app.keyboards import admin_crew_persona_kb
    from app.services.crew import get_crew
    from app.services.personas import list_personas

    async with SessionLocal() as session:
        crew = await get_crew(session, crew_id)
        if crew is None or crew.kind.value == "solo":
            return False
        rows = await list_personas(session, include_inactive=False)
        cur = (crew.persona_slug or "").strip() or None
        name = crew.name
    entries = [{"slug": r.slug, "title": r.title} for r in rows]
    text = (
        f"{ui.b('Личность тусовки')}\n"
        f"{ui.esc(name)} · <code>#{crew_id}</code>\n"
        f"Сейчас: <code>{ui.esc(cur or 'по умолчанию')}</code>\n"
        "Влияет на session_group / week_group / chat_group / article этого чата."
    )
    kb = admin_crew_persona_kb(crew_id, entries, current_slug=cur)
    if edit:
        await safe_edit_text(message, text, reply_markup=kb)
    else:
        await message.answer(text, reply_markup=kb)
    return True


@router.callback_query(F.data.regexp(r"^adm:crew:\d+:persona$"))
async def adm_crew_persona_menu(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    crew_id = int(callback.data.split(":")[2])
    ok = await _render_crew_persona_menu(callback.message, crew_id, edit=True)
    if not ok:
        await callback.answer("Только для group-тусовки", show_alert=True)
        return
    await callback.answer()


@router.callback_query(F.data.regexp(r"^adm:crew:\d+:persona:clear$"))
async def adm_crew_persona_clear(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    crew_id = int(callback.data.split(":")[2])
    from app.services.personas import set_crew_persona

    try:
        async with SessionLocal() as session:
            await set_crew_persona(session, crew_id, None)
    except ValueError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await _render_crew_persona_menu(callback.message, crew_id, edit=True)
    await callback.answer("Сброшено на дефолт")


@router.callback_query(F.data.regexp(r"^adm:crew:\d+:persona:set:.+$"))
async def adm_crew_persona_set(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")
    crew_id = int(parts[2])
    slug = parts[-1]
    from app.services.personas import set_crew_persona

    try:
        async with SessionLocal() as session:
            await set_crew_persona(session, crew_id, slug)
    except ValueError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await _render_crew_persona_menu(callback.message, crew_id, edit=True)
    await callback.answer(f"Личность → {slug}")


def _fmt_quota(n: int) -> str:
    n = int(n)
    if abs(n) >= 1_000_000:
        v = n / 1_000_000
        s = f"{v:.1f}".rstrip("0").rstrip(".")
        return f"{s}M"
    if abs(n) >= 1_000:
        return f"{n // 1000}k"
    return str(n)


def _fmt_quota_bar(*, used: int, limit: int, pack: int) -> str:
    ceiling = max(0, int(limit)) + max(0, int(pack))
    bar = f"{_fmt_quota(used)} / {_fmt_quota(ceiling)}"
    if pack:
        bar += f" (пак {_fmt_quota(pack)})"
    return bar


async def _render_quota_screen(message, *, edit: bool = True) -> None:
    from app.services.ai_quota import (
        QuotaScope,
        ensure_quota_settings,
        get_default_crew,
        get_default_solo,
        is_quota_enforced,
        snapshot_for,
        top_burned_this_month,
    )

    async with SessionLocal() as session:
        await ensure_quota_settings(session)
        enabled = await is_quota_enforced(session)
        d_solo = await get_default_solo(session)
        d_crew = await get_default_crew(session)
        top = await top_burned_this_month(session, limit=6)
        user_rows: list[tuple[dict, object]] = []
        for row in top.get("users") or []:
            uid = row.get("user_id")
            if uid is None:
                continue
            snap = await snapshot_for(session, QuotaScope("user", int(uid)))
            user_rows.append((row, snap))
        crew_rows: list[tuple[dict, object]] = []
        for row in top.get("crews") or []:
            cid = row.get("crew_id")
            if cid is None:
                continue
            snap = await snapshot_for(session, QuotaScope("crew", int(cid)))
            crew_rows.append((row, snap))
    month = top.get("month") or "?"
    lines = [
        f"{ui.b('Лимиты ИИ')}",
        f"Месяц · <code>{ui.esc(month)}</code> · "
        f"{'вкл' if enabled else 'выкл'}",
        f"Дефолт соло · <b>{_fmt_quota(d_solo)}</b> · "
        f"тусовка · <b>{_fmt_quota(d_crew)}</b>",
        "",
        "<b>Топ юзеры</b> · израсходовано / потолок",
    ]
    if not user_rows:
        lines.append("<i>пусто</i>")
    else:
        for row, snap in user_rows:
            lines.append(
                f"· {ui.esc(str(row.get('name')))} "
                f"<code>#{row.get('user_id')}</code> · "
                f"<b>{_fmt_quota_bar(used=snap.used, limit=snap.limit, pack=snap.pack)}</b>"
            )
    lines.append("")
    lines.append("<b>Топ тусовки</b> · израсходовано / потолок")
    if not crew_rows:
        lines.append("<i>пусто</i>")
    else:
        for row, snap in crew_rows:
            lines.append(
                f"· {ui.esc(str(row.get('name')))} "
                f"<code>crew#{row.get('crew_id')}</code> · "
                f"<b>{_fmt_quota_bar(used=snap.used, limit=snap.limit, pack=snap.pack)}</b>"
            )
    lines.append("")
    lines.append(
        "Лимит юзеру: <code>user_id число</code> или "
        "<code>user_id -</code> (сброс).\n"
        "+пакет: <code>user_id сумма</code>."
    )
    text = "\n".join(lines)
    kb = admin_quota_kb(enabled=enabled)
    if edit:
        await safe_edit_text(message, text, reply_markup=kb)
    else:
        await message.answer(text, reply_markup=kb)


@router.callback_query(F.data == "adm:quota")
async def adm_quota_screen(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await _render_quota_screen(callback.message, edit=True)
    await callback.answer()


@router.callback_query(F.data == "adm:quota:toggle")
async def adm_quota_toggle(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.services.ai_quota import is_quota_enforced, set_quota_enforced

    async with SessionLocal() as session:
        on = await is_quota_enforced(session)
        await set_quota_enforced(session, not on)
    await _render_quota_screen(callback.message, edit=True)
    await callback.answer("Лимиты " + ("выкл" if on else "вкл"))


@router.callback_query(F.data == "adm:quota:def:solo")
async def adm_quota_def_solo(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(AdminSG.quota_set_default_solo)
    await callback.message.answer(
        "Дефолт соло (месяц, единицы Tokenn quota).\n"
        "Число, например <code>2000000</code>.\n/cancel — отмена."
    )
    await callback.answer()


@router.callback_query(F.data == "adm:quota:def:crew")
async def adm_quota_def_crew(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(AdminSG.quota_set_default_crew)
    await callback.message.answer(
        "Дефолт тусовки (месяц, единицы Tokenn quota).\n"
        "Число, например <code>5000000</code>.\n/cancel — отмена."
    )
    await callback.answer()


@router.message(AdminSG.quota_set_default_solo)
async def adm_quota_set_default_solo_msg(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _full_admin(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    raw = (message.text or "").strip()
    if raw in {"/cancel", "отмена", "Отмена"}:
        await state.clear()
        await message.answer("Отменено.")
        return
    try:
        value = int(raw.replace("_", "").replace(" ", ""))
    except ValueError:
        await message.answer("Нужно целое число. Ещё раз или /cancel.")
        return
    from app.services.ai_quota import set_default_solo

    async with SessionLocal() as session:
        v = await set_default_solo(session, value)
    await state.clear()
    await message.answer(f"Дефолт соло → {_fmt_quota(v)}")
    await _render_quota_screen(message, edit=False)


@router.message(AdminSG.quota_set_default_crew)
async def adm_quota_set_default_crew_msg(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _full_admin(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    raw = (message.text or "").strip()
    if raw in {"/cancel", "отмена", "Отмена"}:
        await state.clear()
        await message.answer("Отменено.")
        return
    try:
        value = int(raw.replace("_", "").replace(" ", ""))
    except ValueError:
        await message.answer("Нужно целое число. Ещё раз или /cancel.")
        return
    from app.services.ai_quota import set_default_crew

    async with SessionLocal() as session:
        v = await set_default_crew(session, value)
    await state.clear()
    await message.answer(f"Дефолт тусовки → {_fmt_quota(v)}")
    await _render_quota_screen(message, edit=False)


@router.callback_query(F.data == "adm:quota:user:set")
async def adm_quota_user_set_ask(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(AdminSG.quota_set_user)
    await callback.message.answer(
        "Лимит юзеру: <code>user_id число</code> или "
        "<code>user_id -</code> (сброс на дефолт).\n/cancel — отмена."
    )
    await callback.answer()


@router.callback_query(F.data == "adm:quota:user:grant")
async def adm_quota_user_grant_ask(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(AdminSG.quota_grant_user)
    await callback.message.answer(
        "+пакет юзеру: <code>user_id сумма</code> "
        "(можно отрицательное).\n/cancel — отмена."
    )
    await callback.answer()


@router.message(AdminSG.quota_set_user)
async def adm_quota_set_user_msg(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _full_admin(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    raw = (message.text or "").strip()
    if raw in {"/cancel", "отмена", "Отмена"}:
        await state.clear()
        await message.answer("Отменено.")
        return
    parts = raw.replace(",", " ").split()
    if len(parts) != 2:
        await message.answer("Формат: <code>user_id число|-</code>")
        return
    try:
        uid = int(parts[0])
    except ValueError:
        await message.answer("user_id — целое.")
        return
    from app.services.ai_quota import QuotaScope, format_quota_short, set_month_limit

    value: int | None
    if parts[1] in {"-", "default", "def", "null"}:
        value = None
    else:
        try:
            value = int(parts[1].replace("_", ""))
        except ValueError:
            await message.answer("Второе поле: число или -")
            return
    try:
        async with SessionLocal() as session:
            snap = await set_month_limit(session, QuotaScope("user", uid), value)
    except ValueError as exc:
        await message.answer(str(exc))
        return
    await state.clear()
    await message.answer(f"Ок · {ui.esc(format_quota_short(snap))}")
    await _render_quota_screen(message, edit=False)


@router.message(AdminSG.quota_grant_user)
async def adm_quota_grant_user_msg(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _full_admin(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    raw = (message.text or "").strip()
    if raw in {"/cancel", "отмена", "Отмена"}:
        await state.clear()
        await message.answer("Отменено.")
        return
    parts = raw.replace(",", " ").split()
    if len(parts) != 2:
        await message.answer("Формат: <code>user_id сумма</code>")
        return
    try:
        uid = int(parts[0])
        amount = int(parts[1].replace("_", ""))
    except ValueError:
        await message.answer("Нужны два целых: user_id сумма")
        return
    from app.services.ai_quota import QuotaScope, format_quota_short, grant_pack

    try:
        async with SessionLocal() as session:
            snap = await grant_pack(
                session, QuotaScope("user", uid), amount, reason="admin_ui"
            )
    except ValueError as exc:
        await message.answer(str(exc))
        return
    await state.clear()
    await message.answer(f"Пакет · {ui.esc(format_quota_short(snap))}")
    await _render_quota_screen(message, edit=False)


async def _group_crew_quota_scope(session):
    from app.services.ai_quota import QuotaScope, resolve_crew_id_for_group

    group = (await session.execute(select(GroupChat).limit(1))).scalar_one_or_none()
    if group is None:
        return None, None
    cid = await resolve_crew_id_for_group(session, group.id)
    if cid is None:
        return group, None
    return group, QuotaScope("crew", cid)


@router.callback_query(F.data == "adm:quota:crew")
async def adm_quota_crew(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.services.ai_quota import format_quota_short, snapshot_for

    async with SessionLocal() as session:
        group, scope = await _group_crew_quota_scope(session)
        if group is None:
            await callback.answer("Сначала добавь бота в чат", show_alert=True)
            return
        if scope is None:
            await callback.answer("Нет group-crew у чата", show_alert=True)
            return
        snap = await snapshot_for(session, scope)
    text = (
        f"{ui.b('Лимит ИИ тусовки')}\n"
        f"Чат · {ui.esc(group.title or str(group.chat_id))}\n"
        f"<code>{ui.esc(format_quota_short(snap))}</code>\n"
        f"override · <code>{snap.override if snap.override is not None else 'дефолт'}</code>"
    )
    await safe_edit_text(
        callback.message, text, reply_markup=admin_crew_quota_kb()
    )
    await callback.answer()


@router.callback_query(F.data == "adm:quota:crew:set")
async def adm_quota_crew_set_ask(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(AdminSG.quota_set_crew)
    await callback.message.answer(
        "Лимит месяца для тусовки — число (или <code>-</code> на дефолт).\n"
        "/cancel — отмена."
    )
    await callback.answer()


@router.callback_query(F.data == "adm:quota:crew:grant")
async def adm_quota_crew_grant_ask(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(AdminSG.quota_grant_crew)
    await callback.message.answer(
        "+пакет тусовке — целое число (можно −).\n/cancel — отмена."
    )
    await callback.answer()


@router.callback_query(F.data == "adm:quota:crew:clear")
async def adm_quota_crew_clear(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin"):
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.services.ai_quota import format_quota_short, set_month_limit

    async with SessionLocal() as session:
        _group, scope = await _group_crew_quota_scope(session)
        if scope is None:
            await callback.answer("Нет crew", show_alert=True)
            return
        snap = await set_month_limit(session, scope, None)
    await callback.answer("Сброшено")
    text = (
        f"{ui.b('Лимит ИИ тусовки')}\n"
        f"<code>{ui.esc(format_quota_short(snap))}</code>"
    )
    await safe_edit_text(
        callback.message, text, reply_markup=admin_crew_quota_kb()
    )


@router.message(AdminSG.quota_set_crew)
async def adm_quota_set_crew_msg(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _full_admin(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    raw = (message.text or "").strip()
    if raw in {"/cancel", "отмена", "Отмена"}:
        await state.clear()
        await message.answer("Отменено.")
        return
    from app.services.ai_quota import format_quota_short, set_month_limit

    value: int | None
    if raw in {"-", "default", "def", "null"}:
        value = None
    else:
        try:
            value = int(raw.replace("_", "").replace(" ", ""))
        except ValueError:
            await message.answer("Нужно число или -")
            return
    async with SessionLocal() as session:
        _group, scope = await _group_crew_quota_scope(session)
        if scope is None:
            await message.answer("Нет group-crew")
            return
        snap = await set_month_limit(session, scope, value)
    await state.clear()
    await message.answer(f"Ок · {ui.esc(format_quota_short(snap))}")


@router.message(AdminSG.quota_grant_crew)
async def adm_quota_grant_crew_msg(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if not await _full_admin(message.from_user.id, message.from_user.full_name or "Admin"):
        return
    raw = (message.text or "").strip()
    if raw in {"/cancel", "отмена", "Отмена"}:
        await state.clear()
        await message.answer("Отменено.")
        return
    try:
        amount = int(raw.replace("_", "").replace(" ", ""))
    except ValueError:
        await message.answer("Нужно целое число")
        return
    from app.services.ai_quota import format_quota_short, grant_pack

    async with SessionLocal() as session:
        _group, scope = await _group_crew_quota_scope(session)
        if scope is None:
            await message.answer("Нет group-crew")
            return
        snap = await grant_pack(
            session, scope, amount, reason="admin_ui_hours"
        )
    await state.clear()
    await message.answer(f"Пакет · {ui.esc(format_quota_short(snap))}")


@router.callback_query(F.data.startswith("adm:nntoggle:"))
async def adm_nn_toggle(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.config import get_settings
    from app.db.session import SessionLocal
    from app.keyboards import admin_nn_load_kb
    from app.services.llm_providers import set_coach_enabled
    from app.services.nn_client import fetch_nn_load, invalidate_status_cache

    want_on = callback.data.endswith(":1")
    if want_on and not get_settings().nn_enabled:
        await callback.answer(
            "В .env стоит NN_ENABLED=false — сначала включи там",
            show_alert=True,
        )
        return
    async with SessionLocal() as session:
        await set_coach_enabled(session, want_on)
    invalidate_status_cache()
    data = await fetch_nn_load()
    text = _format_nn_load(data)
    providers = (data or {}).get("providers") or []
    coach_on = bool((data or {}).get("coach_enabled", True))
    await callback.message.edit_text(
        text,
        reply_markup=admin_nn_load_kb(
            providers=providers, coach_enabled=coach_on
        ),
    )
    await callback.answer("ИИ включён" if want_on else "ИИ выключен")


@router.callback_query(F.data.startswith("adm:nnprov:"))
async def adm_nn_set_provider(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    pid = callback.data.split(":")[-1].strip().lower()
    from app.db.session import SessionLocal
    from app.keyboards import admin_nn_load_kb
    from app.services.llm_providers import (
        get_provider_spec,
        provider_configured,
        set_active_provider,
    )
    from app.services.nn_client import fetch_nn_load, invalidate_status_cache

    spec = get_provider_spec(pid)
    if spec is None:
        await callback.answer("Неизвестный провайдер", show_alert=True)
        return
    if not provider_configured(spec):
        await callback.answer(
            f"Нет ключа для {spec.label} — добавь в .env",
            show_alert=True,
        )
        return
    async with SessionLocal() as session:
        ok = await set_active_provider(session, pid)
    if not ok:
        await callback.answer("Не удалось переключить", show_alert=True)
        return
    invalidate_status_cache()
    data = await fetch_nn_load()
    text = _format_nn_load(data)
    providers = (data or {}).get("providers") or []
    coach_on = bool((data or {}).get("coach_enabled", True))
    await callback.message.edit_text(
        text,
        reply_markup=admin_nn_load_kb(
            providers=providers, coach_enabled=coach_on
        ),
    )
    await callback.answer(f"Активен: {spec.label}")


_ACT_LOG_PAGE = 8


def _parse_actlogs_callback(data: str) -> tuple[int | None, int]:
    """Parse adm:actlogs:{page} or adm:actlogs:u:{uid}:{page} -> (user_id|None, page)."""
    parts = data.split(":")
    # adm actlogs 0
    # adm actlogs u 12 0
    if len(parts) >= 5 and parts[2] == "u":
        return int(parts[3]), int(parts[4])
    return None, int(parts[2])


def _parse_actlog_detail_callback(data: str) -> tuple[int, int | None, int]:
    """Parse adm:actlog:{id}:{page} or adm:actlog:{id}:u:{uid}:{page}."""
    parts = data.split(":")
    # adm actlog 5 0
    # adm actlog 5 u 12 0
    log_id = int(parts[2])
    if len(parts) >= 6 and parts[3] == "u":
        return log_id, int(parts[4]), int(parts[5])
    page = int(parts[3]) if len(parts) > 3 else 0
    return log_id, None, page


def _format_action_log_card(row: dict) -> str:
    when = ui.format_user_datetime(row.get("created_at"))
    code = ui.esc(row.get("code") or "?")
    name = ui.esc(row.get("name") or "—")
    label = ui.esc(row.get("label") or row.get("action") or "?")
    action = ui.esc(row.get("action") or "?")
    detail = ui.esc(row.get("detail") or "—")
    et = row.get("entity_type")
    eid = row.get("entity_id")
    entity = f"{et}#{eid}" if et else "—"
    return (
        f"{ui.BTN_ADM_ACTION_LOGS}\n"
        f"#{row.get('id')} · {when}\n"
        f"{code} · {name}\n"
        f"{label} (<code>{action}</code>)\n"
        f"Деталь: {detail}\n"
        f"Сущность: {ui.esc(entity)}"
    )


@router.callback_query(F.data.startswith("adm:actlogs:"))
async def adm_action_logs(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.keyboards import admin_action_logs_kb
    from app.services.user_actions import list_actions

    try:
        filter_uid, page = _parse_actlogs_callback(callback.data)
    except (ValueError, IndexError):
        filter_uid, page = None, 0
    page = max(0, page)
    async with SessionLocal() as session:
        items, total = await list_actions(
            session,
            user_id=filter_uid,
            offset=page * _ACT_LOG_PAGE,
            limit=_ACT_LOG_PAGE,
        )
        who = ""
        if filter_uid is not None:
            target = await session.get(User, filter_uid)
            if target:
                who = f" · {target.short_code} {target.display_name}"
    text = (
        f"{ui.BTN_ADM_ACTION_LOGS}{who}\n"
        f"Всего: {total}. Нажми строку — полный detail."
    )
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=admin_action_logs_kb(
            items,
            page=page,
            total=total,
            page_size=_ACT_LOG_PAGE,
            user_id=filter_uid,
        ),
    )
    await callback.answer()


@router.callback_query(
    F.data.startswith("adm:actlog:") & ~F.data.startswith("adm:actlogs:")
)
async def adm_action_log_detail(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    user = await _full_admin(callback.from_user.id, callback.from_user.full_name or "Admin")
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    from app.keyboards import admin_action_log_detail_kb
    from app.services.user_actions import get_action

    try:
        log_id, filter_uid, page = _parse_actlog_detail_callback(callback.data)
    except (ValueError, IndexError):
        await callback.answer("Битый id", show_alert=True)
        return
    async with SessionLocal() as session:
        row = await get_action(session, log_id)
    if not row:
        await callback.answer("Не найдено", show_alert=True)
        return
    await safe_edit_text(
        callback.message,
        _format_action_log_card(row),
        reply_markup=admin_action_log_detail_kb(
            log_id, page, user_id=filter_uid
        ),
    )
    await callback.answer()
