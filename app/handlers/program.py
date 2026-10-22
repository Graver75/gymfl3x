from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select

from app import ui_copy as ui
from app.config import get_settings
from app.db.models import WorkoutTemplate
from app.db.session import SessionLocal
from app.filters import PrivateChat
from app.keyboards import (
    main_menu,
    program_advice_kb,
    program_card_kb,
    program_empty_kb,
    program_pick_kb,
)
from app.services.reminders import WEEKDAY_NAMES, get_template_for_weekday
from app.services.telegram_safe import safe_edit_text
from app.services.users import can_open_admin, get_or_create_user

router = Router(name="program")
router.message.filter(PrivateChat())


async def _ensure_onboarded(message: Message):
    if message.from_user is None:
        return None
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            message.from_user.id,
            message.from_user.full_name or "Athlete",
        )
        if not user.onboarding_done:
            await message.answer(
                "Сначала познакомься с тренером — просто напиши мне."
            )
            return None
        return user


def _format_template(template: WorkoutTemplate) -> str:
    lines = [f"{ui.ICO_EXERCISE} {ui.b(template.name)} (#{ui.esc(template.hashtag)})"]
    if not template.exercises:
        lines.append("  (упражнений пока нет)")
    for ex in template.exercises:
        lines.append(
            f"  {ex.position + 1}. {ui.b(ex.name)} — "
            f"{ex.target_sets}×{ex.target_reps_min}-{ex.target_reps_max}, "
            f"шаг {ex.weight_step:g} кг"
        )
    return "\n".join(lines)



async def _can_change_program(crew_id: int | None) -> bool:
    if crew_id is None:
        return False
    from app.services.program_proposal import can_offer_change

    async with SessionLocal() as session:
        return await can_offer_change(session, crew_id)


async def _program_payload(
    crew_id: int | None = None, *, title: str | None = None
) -> tuple[str, int | None] | None:
    """Return (html, alarm_or_none) or None if no templates."""
    from app.services.program_review import build_program_card_text

    async with SessionLocal() as session:
        q = select(WorkoutTemplate).limit(1)
        if crew_id is not None:
            q = q.where(WorkoutTemplate.crew_id == crew_id)
        templates = (await session.execute(q)).scalars().first()
        if not templates:
            return None
        return await build_program_card_text(session, crew_id=crew_id, title=title)


async def _user_programs(telegram_id: int, full_name: str):
    """(active crew, all user's crews) after fix_active_crew."""
    from app.services.crew import fix_active_crew, list_user_crews

    async with SessionLocal() as session:
        db = await get_or_create_user(session, telegram_id, full_name)
        await fix_active_crew(session, db)
        await session.commit()
        crews = await list_user_crews(session, db.id)
        active = next((c for c in crews if c.id == db.active_crew_id), None)
    return active, crews


def _program_title(active, crews) -> str:
    from app.db.models import CrewKind

    name = active.name if active else "—"
    is_group = bool(active and active.kind == CrewKind.group)
    line = f"{ui.b(f'{ui.BTN_PROGRAM} · {name}')}\n<i>{ui.program_kind_label(is_group)}</i>"
    if len(crews) > 1:
        line += f" · доступно программ: {len(crews)}"
    return line


async def _program_card(telegram_id: int, full_name: str):
    """(text, keyboard) for the Program screen of the user's active program."""
    active, crews = await _user_programs(telegram_id, full_name)
    crew_id = active.id if active else None
    title = _program_title(active, crews)
    can_pick = len(crews) > 1
    payload = await _program_payload(crew_id, title=title)
    if payload is None:
        hint = (
            f"Дни ещё не заданы. Выбери другую программу или спроси админа (кнопка «{ui.BTN_ADMIN}»)."
            if can_pick
            else f"Дни ещё не заданы. Админ: кнопка «{ui.BTN_ADMIN}»."
        )
        return f"{title}\n\n{hint}", program_empty_kb(can_pick=can_pick)
    text, alarm = payload
    can_change = await _can_change_program(crew_id)
    return text, program_card_kb(alarm, can_change=can_change, can_pick=can_pick)


@router.message(Command("program"))
@router.message(F.text == ui.BTN_PROGRAM)
async def show_program(message: Message) -> None:
    user = await _ensure_onboarded(message)
    if not user:
        return
    text, kb = await _program_card(
        message.from_user.id, message.from_user.full_name or "Athlete"
    )
    if len(text) > 4000:
        text = text[:3990] + "…"
    await message.answer(text, reply_markup=kb or main_menu(user=user))


@router.callback_query(F.data == "prog:pick")
async def prog_pick(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    from app.db.models import CrewKind

    active, crews = await _user_programs(
        callback.from_user.id, callback.from_user.full_name or "Athlete"
    )
    programs = [(c.id, c.name, c.kind == CrewKind.group) for c in crews]
    lines = [ui.b(ui.BTN_PROGRAM_PICK), ""]
    for cid, name, is_group in programs:
        mark = "✅" if active and cid == active.id else (
            ui.ICO_GROUP_PROGRAM if is_group else ui.ICO_SOLO_PROGRAM
        )
        lines.append(f"{mark} {ui.b(name)} — <i>{ui.program_kind_label(is_group)}</i>")
    lines += ["", "Тренировка, «Сегодня» и советы ИИ пойдут по выбранной программе."]
    await safe_edit_text(
        callback.message,
        "\n".join(lines),
        reply_markup=program_pick_kb(programs, active.id if active else None),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("prog:use:"))
async def prog_use(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    from app.services.crew import set_active_program
    from app.services.user_actions import log_action

    try:
        crew_id = int(callback.data.rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Ошибка", show_alert=True)
        return
    async with SessionLocal() as session:
        db = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        changed = db.active_crew_id != crew_id
        ok = await set_active_program(session, db, crew_id)
        await session.commit()
        db_id = db.id
    if not ok:
        await callback.answer("Эта программа тебе недоступна", show_alert=True)
        return
    if changed:
        await log_action(db_id, "program.pick", entity_type="crew", entity_id=crew_id)
    text, kb = await _program_card(
        callback.from_user.id, callback.from_user.full_name or "Athlete"
    )
    if len(text) > 4000:
        text = text[:3990] + "…"
    await safe_edit_text(callback.message, text, reply_markup=kb)
    await callback.answer("Программа выбрана" if changed else "Уже активна")


@router.callback_query(F.data == "prog:ai")
async def prog_ai_open(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    from app.services.crew import fix_active_crew
    from app.services.program_review import (
        format_advice_view,
        load_alarm_level,
        load_stored_advice,
    )
    from app.services.users import get_or_create_user

    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        await fix_active_crew(session, user)
        await session.commit()
        crew_id = user.active_crew_id
        advice = await load_stored_advice(session, crew_id=crew_id)
        alarm = await load_alarm_level(session, crew_id=crew_id)
    if not advice:
        await callback.answer("Совета пока нет", show_alert=True)
        return
    text = format_advice_view(advice, alarm_level=alarm)
    if len(text) > 4000:
        text = text[:3990] + "…"
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=program_advice_kb(),
    )
    await callback.answer()


@router.callback_query(F.data == "prog:log")
async def prog_log_open(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    from app.services.crew import fix_active_crew
    from app.services.program_changelog import (
        CHANGE_LOG_LIMIT,
        format_changelog_html,
        list_program_changes,
    )

    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        await fix_active_crew(session, user)
        await session.commit()
        crew_id = user.active_crew_id
        changes = await list_program_changes(
            session, limit=CHANGE_LOG_LIMIT, crew_id=crew_id, athlete_facing=True
        )
    text = format_changelog_html(changes)
    if len(text) > 4000:
        text = text[:3990] + "…"
    await safe_edit_text(
        callback.message,
        text,
        reply_markup=program_advice_kb(),
    )
    await callback.answer()


@router.callback_query(F.data == "prog:back")
async def prog_ai_back(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None:
        return
    text, kb = await _program_card(
        callback.from_user.id, callback.from_user.full_name or "Athlete"
    )
    if len(text) > 4000:
        text = text[:3990] + "…"
    await safe_edit_text(callback.message, text, reply_markup=kb)
    await callback.answer()


@router.message(Command("today"))
@router.message(F.text == ui.BTN_TODAY)
async def show_today(message: Message) -> None:
    user = await _ensure_onboarded(message)
    if not user:
        return

    settings = get_settings()
    today = datetime.now(ZoneInfo(settings.timezone)).date()
    weekday = today.weekday()

    async with SessionLocal() as session:
        from app.services.crew import fix_active_crew

        db = await get_or_create_user(
            session, message.from_user.id, message.from_user.full_name or "Athlete"
        )
        await fix_active_crew(session, db)
        await session.commit()
        template = await get_template_for_weekday(
            session, weekday, crew_id=db.active_crew_id
        )

    kb = main_menu(user=user)
    if not template:
        await message.answer(
            f"{ui.b(ui.BTN_TODAY)} {ui.b(WEEKDAY_NAMES[weekday])} — "
            "по графику отдых / день не назначен.",
            reply_markup=kb,
        )
        return

    await message.answer(
        f"{ui.b(ui.BTN_TODAY)} {ui.b(WEEKDAY_NAMES[weekday])} — {ui.b(template.name)}\n"
        f"#{ui.esc(template.hashtag)}\n\n"
        + _format_template(template)
        + f"\n\nЖми «{ui.b(ui.BTN_WORKOUT)}», чтобы логировать.",
        reply_markup=kb,
    )
