from __future__ import annotations

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy import delete, select
from sqlalchemy.orm import selectinload

from app.config import get_settings
from app.db.models import (
    Difficulty,
    ExerciseArchive,
    ExerciseNoteLog,
    LogLevel,
    SessionSet,
    SessionStatus,
    TemplateExercise,
    User,
    UserExerciseState,
    WorkoutSession,
    WorkoutTemplate,
)
from app.db.session import SessionLocal
from app.filters import PrivateChat
from app.services.timeutil import utc_now
from app.keyboards import (
    after_set_kb,
    difficulty_kb,
    main_menu,
    reps_kb,
    rpe_kb,
    scale_1_5_kb,
    weight_kb,
    workout_archive_kb,
    workout_exercise_kb,
    workout_mode_kb,
    workout_reset_confirm_kb,
    workout_templates_kb,
)
from app.services.archive import list_archive, upsert_archive
from app import ui_copy as ui
from app.services.history import (
    build_smart_presets,
    exercise_personal_records,
    format_pr_line,
)
from app.services.metrics_log import log_exercise_note
from app.services.progression import (
    DIFFICULTY_LABELS,
    format_logged_parts,
    format_session_exercise,
    suggest_next_weight,
)
from app.services.recap import build_personal_retrospective
from app.services.reminders import WEEKDAY_NAMES, get_template_for_weekday
from app.services.coach_delivery import run_coach_and_reply
from app.services.nn_client import NnStatus, get_nn_status
from app.services.user_actions import log_action
from app.services.strength_levels import (
    evaluate_logged_exercise,
    format_level_feedback,
)
from app.services.users import can_open_admin, get_or_create_user
from app.services.workout_ui import (
    load_template_with_exercises,
    next_exercise_id,
    resolve_exercise,
    rest_line,
    session_map_text,
    touch_action_iso,
    weight_hints_for_user,
)
from app.states import WorkoutSG

router = Router(name="workout")
router.message.filter(PrivateChat())
router.callback_query.filter(PrivateChat())


def _user_log_level(user: User) -> LogLevel:
    level = getattr(user, "log_level", None)
    if isinstance(level, LogLevel):
        return level
    try:
        return LogLevel(level) if level else LogLevel.minimal
    except ValueError:
        return LogLevel.minimal


async def _load_user(telegram_id: int, full_name: str) -> User | None:
    async with SessionLocal() as session:
        user = await get_or_create_user(session, telegram_id, full_name)
        if not user.onboarding_done:
            return None
        session.expunge(user)
        return user


async def _active_session(session, user_id: int) -> WorkoutSession | None:
    result = await session.execute(
        select(WorkoutSession)
        .where(
            WorkoutSession.user_id == user_id,
            WorkoutSession.status == SessionStatus.active,
        )
        .options(
            selectinload(WorkoutSession.sets),
            selectinload(WorkoutSession.template).selectinload(WorkoutTemplate.exercises),
        )
        .order_by(WorkoutSession.id.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def _get_state(session, user_id: int, exercise_id: int) -> UserExerciseState | None:
    result = await session.execute(
        select(UserExerciseState).where(
            UserExerciseState.user_id == user_id,
            UserExerciseState.exercise_id == exercise_id,
        )
    )
    return result.scalar_one_or_none()


async def _done_exercise_ids(ws: WorkoutSession) -> set[int]:
    return {s.exercise_id for s in ws.sets if s.exercise_id is not None}


def _sets_for_exercise(
    ws: WorkoutSession,
    *,
    exercise_id: int | None = None,
    exercise_name: str | None = None,
) -> list:
    from app.services.archive import name_key

    rows = []
    key = name_key(exercise_name) if exercise_name else None
    for s in ws.sets:
        if exercise_id is not None and s.exercise_id == exercise_id:
            rows.append(s)
        elif key and name_key(s.exercise_name) == key:
            rows.append(s)
    rows.sort(
        key=lambda s: (s.set_number or 0, s.drop_index or 0, s.id or 0)
    )
    return rows


def _current_session_log_line(
    ws: WorkoutSession | None,
    *,
    exercise_id: int | None = None,
    exercise_name: str | None = None,
) -> str:
    if ws is None:
        return ""
    rows = _sets_for_exercise(
        ws, exercise_id=exercise_id, exercise_name=exercise_name
    )
    text = format_session_exercise(rows)
    if not text:
        return ""
    return f"\n{ui.label_now(text)}"


def _session_results_by_exercise(ws: WorkoutSession) -> dict[int, str]:
    from collections import defaultdict

    by_id: dict[int, list] = defaultdict(list)
    for s in ws.sets:
        if s.exercise_id is None:
            continue
        by_id[int(s.exercise_id)].append(s)
    out: dict[int, str] = {}
    for eid, rows in by_id.items():
        rows.sort(key=lambda s: (s.set_number or 0, s.drop_index or 0, s.id or 0))
        text = format_session_exercise(rows)
        if text:
            out[eid] = text
    return out


async def _show_session_map(
    message_or_cb_message,
    state: FSMContext,
    *,
    user_id: int,
    template: WorkoutTemplate,
    ws: WorkoutSession,
    prefix: str = "",
    edit: bool = True,
) -> None:
    async with SessionLocal() as session:
        result = await session.execute(
            select(WorkoutSession)
            .where(WorkoutSession.id == ws.id)
            .options(selectinload(WorkoutSession.sets))
        )
        fresh = result.scalar_one()
        done = await _done_exercise_ids(fresh)
        hints = await weight_hints_for_user(session, user_id, template.exercises)
        results = _session_results_by_exercise(fresh)
    nxt = next_exercise_id(template.exercises, done)
    text = session_map_text(
        template.name, template.exercises, done, session_results=results
    )
    if prefix:
        text = f"{prefix}\n\n{text}"
    kb = workout_exercise_kb(
        template.exercises,
        done,
        weight_hints=hints,
        session_results=results,
        next_id=nxt,
        can_reset=bool(done),
    )
    await state.set_state(WorkoutSG.pick_exercise)
    await state.update_data(session_id=ws.id, template_id=template.id)
    if edit:
        await message_or_cb_message.edit_text(text, reply_markup=kb)
    else:
        await message_or_cb_message.answer(text, reply_markup=kb)


def _unique_set_count(parts: list[dict]) -> int:
    return len({int(p["set_number"]) for p in parts}) if parts else 0


def _set_prompt(data: dict) -> str:
    set_no = int(data.get("current_set") or 1)
    drop = int(data.get("drop_index") or 0)
    return ui.label_set(set_no, drop)


def _ex_title(name: str, data: dict | None = None, exercise=None) -> str:
    machine = None
    if exercise is not None:
        machine = getattr(exercise, "machine_name", None)
    if not machine and data:
        machine = data.get("machine_name")
    return ui.label_exercise(name, machine)


async def _resolve_machine(
    session,
    *,
    name: str,
    exercise=None,
    data: dict | None = None,
) -> str | None:
    """Prefer exercise/FSM machine, else archive prototype."""
    from app.services.archive import resolve_machine_for_name

    for candidate in (
        getattr(exercise, "machine_name", None) if exercise is not None else None,
        (data or {}).get("machine_name"),
    ):
        if candidate and str(candidate).strip():
            return str(candidate).strip()[:128]
    return await resolve_machine_for_name(session, name)


async def _apply_week_plan_to_state(
    state: FSMContext,
    *,
    user_id: int,
    exercise_id: int | None,
    set_number: int,
    drop_index: int = 0,
) -> str:
    """Load AI week plan into FSM; return HTML block for exercise card (or "")."""
    if not exercise_id:
        await state.update_data(
            week_plan=None,
            week_plan_html=None,
            ai_plan_kg=None,
            ai_plan_reps=None,
            ai_plan_rpe=None,
        )
        return ""
    from app.services.week_plan import (
        format_plan_card_html,
        get_plan,
        parse_sets_json,
        plan_to_live_blob,
        set_for_number,
    )

    async with SessionLocal() as session:
        plan = await get_plan(session, user_id=user_id, exercise_id=int(exercise_id))
    if not plan:
        await state.update_data(
            week_plan=None,
            week_plan_html=None,
            ai_plan_kg=None,
            ai_plan_reps=None,
            ai_plan_rpe=None,
        )
        return ""
    sets = parse_sets_json(plan.sets_json)
    row = set_for_number(sets, int(set_number)) if drop_index == 0 else None
    ai_kg = float(row["kg"]) if row and row.get("kg") is not None else None
    ai_reps = int(row["reps"]) if row and row.get("reps") is not None else None
    ai_rpe = int(row["rpe"]) if row and row.get("rpe") is not None else None
    html_block = format_plan_card_html(plan)
    data = await state.get_data()
    updates: dict = {
        "week_plan": plan_to_live_blob(plan),
        "week_plan_html": html_block,
        "ai_plan_kg": ai_kg,
        "ai_plan_reps": ai_reps,
        "ai_plan_rpe": ai_rpe,
    }
    if drop_index == 0 and ai_kg is not None:
        updates["draft_weight"] = ai_kg
        opts = list(data.get("smart_weight_options") or [])
        if ai_kg not in opts:
            opts.insert(0, ai_kg)
        updates["smart_weight_options"] = opts[:6]
    if drop_index == 0 and ai_reps is not None:
        updates["smart_default_reps"] = ai_reps
        ropts = list(data.get("smart_reps_options") or [])
        if ai_reps not in ropts:
            ropts.insert(0, ai_reps)
        updates["smart_reps_options"] = ropts[:6]
    await state.update_data(**updates)
    return html_block


async def _weight_kb_from_data(
    exercise,
    ex_state,
    data: dict,
    draft: float | None = None,
):
    return weight_kb(
        exercise,
        ex_state,
        draft if draft is not None else data.get("draft_weight"),
        weight_options=data.get("smart_weight_options"),
        show_coach=await get_nn_status() == NnStatus.online,
        ai_kg=data.get("ai_plan_kg"),
    )


async def _reps_kb_from_data(
    exercise,
    data: dict,
    last_reps: int | None = None,
):
    preferred = data.get("smart_default_reps")
    if preferred is None:
        preferred = last_reps
    return reps_kb(
        exercise.target_reps_min,
        exercise.target_reps_max,
        preferred,
        reps_options=data.get("smart_reps_options"),
        show_coach=await get_nn_status() == NnStatus.online,
        ai_reps=data.get("ai_plan_reps"),
    )


async def _after_set_kb(
    target_sets: int,
    done_sets: int,
    *,
    grip_switch_label: str | None = None,
    grip_switch_cb: str | None = None,
):
    return after_set_kb(
        target_sets,
        done_sets,
        show_coach=await get_nn_status() == NnStatus.online,
        grip_switch_label=grip_switch_label,
        grip_switch_cb=grip_switch_cb,
    )


async def _resolve_grip_switch(
    session, data: dict
) -> tuple[str | None, str | None]:
    """Return (button label, callback_data) for superset partner, if any.

    A→B (partner later in template): plain «→ партнёр».
    B→A (partner earlier): «→ партнёр · круг» — rest happens after the pair.
    """
    from app.services.forearm_superset_migrate import find_superset_partner

    exercise = await resolve_exercise(session, data)
    if not isinstance(exercise, TemplateExercise) or not exercise.id:
        return None, None
    partner = await find_superset_partner(session, exercise)
    if not partner:
        return None, None
    next_round = (partner.position, partner.id) < (exercise.position, exercise.id)
    return (
        ui.grip_switch_label(partner.name, next_round=next_round),
        f"wo:grip:{partner.id}",
    )


async def _load_presets_into_state(
    state: FSMContext,
    *,
    user_id: int,
    exercise_id: int | None,
    exercise_name: str,
    suggested: float | None,
    working: float | None,
    set_number: int,
    drop_index: int,
    fallback_weight: float | None = None,
    fallback_reps: int | None = None,
    prefer_session: bool = False,
) -> dict:
    async with SessionLocal() as session:
        presets = await build_smart_presets(
            session,
            user_id,
            exercise_id=exercise_id,
            exercise_name=exercise_name,
            suggested_weight=suggested,
            working_weight=working,
            set_number=set_number,
            drop_index=drop_index,
        )
    if prefer_session and fallback_weight is not None:
        draft = float(fallback_weight)
    else:
        draft = presets.default_weight
        if draft is None:
            draft = (
                fallback_weight
                if fallback_weight is not None
                else (suggested or working or 20.0)
            )
    default_reps = presets.default_reps
    if prefer_session and fallback_reps is not None and fallback_reps > 0:
        default_reps = int(fallback_reps)

    weight_options = list(presets.weight_options)
    if prefer_session and fallback_weight is not None:
        fw = float(fallback_weight)
        max_delta = max(2.5 * 4, fw * 0.75, 5.0)
        weight_options = [fw] + [
            w
            for w in weight_options
            if abs(float(w) - fw) >= 0.01 and abs(float(w) - fw) <= max_delta + 1e-6
        ]
        nearby = [max(0.0, fw - 5), max(0.0, fw - 2.5), fw + 2.5, fw + 5]
        for w in nearby:
            if abs(w - fw) >= 0.01 and w not in weight_options:
                weight_options.append(w)
    if drop_index > 0:
        for w in presets.last_drop_weights:
            if w not in weight_options:
                weight_options.insert(0, w)
    if draft not in weight_options:
        weight_options.insert(0, draft)
    weight_options = weight_options[:6]

    reps_options = list(presets.reps_options)
    if prefer_session and fallback_reps is not None and fallback_reps > 0:
        reps_options = [int(fallback_reps)] + [
            r for r in reps_options if r != int(fallback_reps)
        ]
        reps_options = reps_options[:6]

    await state.update_data(
        draft_weight=draft,
        smart_weight_options=weight_options,
        smart_reps_options=reps_options,
        smart_default_reps=default_reps,
        last_parts=presets.last_parts,
        last_pattern_text=presets.last_pattern_text,
        last_pattern_date=presets.last_date,
    )
    return {
        "draft": draft,
        "hint": (
            f"\n{ui.ICO_LAST} Прошлый раз ({presets.last_date}): {presets.last_pattern_text}"
            + (f" {presets.last_difficulty}" if presets.last_difficulty else "")
            if presets.last_pattern_text
            else ""
        ),
        "presets": presets,
    }


@router.message(Command("workout"))
@router.message(F.text == ui.BTN_WORKOUT)
async def start_workout(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    user = await _load_user(
        message.from_user.id,
        message.from_user.full_name or "Athlete",
    )
    if not user:
        await message.answer("Сначала /start.")
        return

    settings = get_settings()
    today = datetime.now(ZoneInfo(settings.timezone)).date()
    weekday = today.weekday()

    async with SessionLocal() as session:
        db_user = await get_or_create_user(
            session, message.from_user.id, message.from_user.full_name or "Athlete"
        )
        existing = await _active_session(session, db_user.id)
        if existing and existing.template_id:
            template = await load_template_with_exercises(session, existing.template_id)
            if template:
                await _show_session_map(
                    message,
                    state,
                    user_id=db_user.id,
                    template=template,
                    ws=existing,
                    prefix="Продолжаем тренировку:",
                    edit=False,
                )
                return
        if existing and not existing.template_id:
            await state.set_state(WorkoutSG.pick_exercise)
            await state.update_data(session_id=existing.id, template_id=None, free_session=True)
            await message.answer(
                "Свободная сессия активна. Добавь упражнение из архива или закончи.",
                reply_markup=workout_exercise_kb([], set()),
            )
            # Offer archive add via separate buttons on a simple kb - patch below
            items = await list_archive(session)
            await message.answer(
                "Выбери упражнение из архива:",
                reply_markup=workout_archive_kb(items),
            )
            await state.set_state(WorkoutSG.pick_archive)
            return

        today_tpl = await get_template_for_weekday(session, weekday)

    await state.set_state(WorkoutSG.pick_mode)
    await state.update_data(session_date=today.isoformat())
    hint = (
        f"{ui.BTN_TODAY} по графику: {today_tpl.name}."
        if today_tpl
        else f"{ui.BTN_TODAY} {WEEKDAY_NAMES[weekday]} — в графике выходной."
    )
    await message.answer(
        f"{hint}\nМеню внизу всегда доступно.",
        reply_markup=main_menu(show_admin=can_open_admin(user)),
    )
    await message.answer(
        "Как стартуем?",
        reply_markup=workout_mode_kb(has_today=bool(today_tpl)),
    )


@router.callback_query(WorkoutSG.pick_mode, F.data == "wo:mode:today")
async def workout_mode_today(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None:
        return
    settings = get_settings()
    today = datetime.now(ZoneInfo(settings.timezone)).date()
    weekday = today.weekday()
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        template = await get_template_for_weekday(session, weekday)
        if not template:
            await callback.answer("Сегодня нет дня в графике", show_alert=True)
            return
        ws = WorkoutSession(
            user_id=user.id,
            template_id=template.id,
            session_date=today,
            status=SessionStatus.active,
            started_at=utc_now(),
        )
        session.add(ws)
        await session.commit()
        await session.refresh(ws)
        await log_action(
            user.id,
            "workout.start",
            detail=f"{template.name} (#{template.hashtag})",
            entity_type="session",
            entity_id=ws.id,
        )
        template = await load_template_with_exercises(session, template.id)
        await _show_session_map(
            callback.message,
            state,
            user_id=user.id,
            template=template,
            ws=ws,
            prefix=f"Старт: {template.name} (#{template.hashtag})",
        )
    await callback.answer()


@router.callback_query(F.data == "wo:mode:free")
@router.callback_query(WorkoutSG.pick_mode, F.data == "wo:mode:free")
async def workout_mode_free(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    async with SessionLocal() as session:
        templates = list(
            (
                await session.execute(select(WorkoutTemplate).order_by(WorkoutTemplate.name))
            ).scalars().all()
        )
    await state.set_state(WorkoutSG.pick_template)
    await callback.message.edit_text(
        f"{ui.BTN_MODE_FREE} — выбери шаблон или упражнение из архива:",
        reply_markup=workout_templates_kb(templates),
    )
    await callback.answer()


@router.callback_query(WorkoutSG.pick_mode, F.data == "wo:mode:back")
@router.callback_query(WorkoutSG.pick_template, F.data == "wo:mode:back")
async def workout_mode_back(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    settings = get_settings()
    today = datetime.now(ZoneInfo(settings.timezone)).date()
    weekday = today.weekday()
    async with SessionLocal() as session:
        today_tpl = await get_template_for_weekday(session, weekday)
    await state.set_state(WorkoutSG.pick_mode)
    hint = (
        f"{ui.BTN_TODAY} по графику: {today_tpl.name}."
        if today_tpl
        else f"{ui.BTN_TODAY} {WEEKDAY_NAMES[weekday]} — в графике выходной."
    )
    await callback.message.edit_text(
        f"{hint}\nКак стартуем?",
        reply_markup=workout_mode_kb(has_today=bool(today_tpl)),
    )
    await callback.answer()


@router.callback_query(WorkoutSG.pick_template, F.data.startswith("wo:tpl:"))
async def workout_pick_template(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None or callback.data is None:
        return
    template_id = int(callback.data.split(":")[-1])
    settings = get_settings()
    today = datetime.now(ZoneInfo(settings.timezone)).date()
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        template = await load_template_with_exercises(session, template_id)
        if not template:
            await callback.answer("Шаблон не найден", show_alert=True)
            return
        ws = WorkoutSession(
            user_id=user.id,
            template_id=template.id,
            session_date=today,
            status=SessionStatus.active,
            notes="free",
            started_at=utc_now(),
        )
        session.add(ws)
        await session.commit()
        await session.refresh(ws)
        await log_action(
            user.id,
            "workout.start",
            detail=f"свободная: {template.name}",
            entity_type="session",
            entity_id=ws.id,
        )
        await _show_session_map(
            callback.message,
            state,
            user_id=user.id,
            template=template,
            ws=ws,
            prefix=f"Свободная: {template.name}",
        )
    await callback.answer()


@router.callback_query(F.data == "wo:arch")
@router.callback_query(WorkoutSG.pick_template, F.data == "wo:arch")
@router.callback_query(F.data.startswith("wo:archp:"))
async def workout_arch_list(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    page = 0
    if callback.data and callback.data.startswith("wo:archp:"):
        page = int(callback.data.split(":")[-1])
    async with SessionLocal() as session:
        items = await list_archive(session)
    await state.set_state(WorkoutSG.pick_archive)
    await callback.message.edit_text(
        "Упражнение из архива:",
        reply_markup=workout_archive_kb(items, page=page),
    )
    await callback.answer()


@router.callback_query(WorkoutSG.pick_archive, F.data.startswith("wo:archpick:"))
async def workout_arch_pick(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None or callback.data is None:
        return
    arch_id = int(callback.data.split(":")[-1])
    settings = get_settings()
    today = datetime.now(ZoneInfo(settings.timezone)).date()
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        item = await session.get(ExerciseArchive, arch_id)
        if not item:
            await callback.answer("Нет в архиве", show_alert=True)
            return
        data = await state.get_data()
        sid = data.get("session_id")
        if sid:
            ws = await session.get(WorkoutSession, sid)
        else:
            ws = WorkoutSession(
                user_id=user.id,
                template_id=None,
                session_date=today,
                status=SessionStatus.active,
                notes="free-archive",
                started_at=utc_now(),
            )
            session.add(ws)
            await session.commit()
            await session.refresh(ws)
            await log_action(
                user.id,
                "workout.start",
                detail=f"архив: {item.name}",
                entity_type="session",
                entity_id=ws.id,
            )
        free = {
            "name": item.name,
            "target_sets": item.target_sets,
            "target_reps_min": item.target_reps_min,
            "target_reps_max": item.target_reps_max,
            "weight_step": item.weight_step,
            "machine_name": None,
        }
        machine_name = await _resolve_machine(
            session, name=item.name, exercise=item
        )
        free["machine_name"] = machine_name
        await state.update_data(
            session_id=ws.id,
            template_id=ws.template_id,
            exercise_id=None,
            free_exercise=free,
            free_session=True,
            draft_reps=None,
            logged=[],
            current_set=1,
            drop_index=0,
            last_action_at=touch_action_iso(),
            machine_name=machine_name,
            live_suggest=None,
        )
        user_id = user.id
        exercise_name = item.name
        suggested = None
        working = None

    loaded = await _load_presets_into_state(
        state,
        user_id=user_id,
        exercise_id=None,
        exercise_name=exercise_name,
        suggested=suggested,
        working=working,
        set_number=1,
        drop_index=0,
    )
    await state.set_state(WorkoutSG.weight)
    data = await state.get_data()
    async with SessionLocal() as session:
        exercise = await resolve_exercise(session, data)
        kb = await _weight_kb_from_data(exercise, None, data)
    target = f"{free['target_sets']}×{free['target_reps_min']}-{free['target_reps_max']}"
    await callback.message.edit_text(
        f"{_ex_title(exercise_name, data)}\n{ui.label_target(target)}{loaded['hint']}"
        f"{rest_line(data)}\n\n{_set_prompt(data)}\nВыбери вес или напиши число:",
        reply_markup=kb,
    )
    await callback.answer()


@router.callback_query(WorkoutSG.pick_exercise, F.data.startswith("wo:ex:"))
async def pick_exercise(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    exercise_id = int(callback.data.split(":")[-1])

    async with SessionLocal() as session:
        exercise = await session.get(TemplateExercise, exercise_id)
        if not exercise:
            await callback.answer("Упражнение удалено")
            return
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        ex_state = await _get_state(session, user.id, exercise_id)
        suggested = None
        working = None
        note = None
        if ex_state:
            suggested = ex_state.suggested_weight or ex_state.working_weight
            working = ex_state.working_weight
            note = ex_state.note
        data_now = await state.get_data()
        next_set = 1
        now_line = ""
        sid = data_now.get("session_id")
        if sid:
            result = await session.execute(
                select(WorkoutSession)
                .where(WorkoutSession.id == sid)
                .options(selectinload(WorkoutSession.sets))
            )
            ws = result.scalar_one_or_none()
            if ws:
                existing_nums = [
                    s.set_number
                    for s in ws.sets
                    if s.exercise_id == exercise_id and (s.set_number or 0) > 0
                ]
                if existing_nums:
                    next_set = max(existing_nums) + 1
                now_line = _current_session_log_line(
                    ws,
                    exercise_id=exercise_id,
                    exercise_name=exercise.name,
                )
        user_id = user.id
        exercise_name = exercise.name
        machine_name = await _resolve_machine(
            session, name=exercise_name, exercise=exercise
        )
        target = f"{exercise.target_sets}×{exercise.target_reps_min}-{exercise.target_reps_max}"
        pr = await exercise_personal_records(
            session, user_id, exercise_id=exercise_id, exercise_name=exercise_name
        )

    await state.update_data(
        exercise_id=exercise_id,
        free_exercise=None,
        draft_reps=None,
        logged=[],
        current_set=next_set,
        drop_index=0,
        last_action_at=touch_action_iso(),
        machine_name=machine_name,
        live_suggest=None,
    )
    loaded = await _load_presets_into_state(
        state,
        user_id=user_id,
        exercise_id=exercise_id,
        exercise_name=exercise_name,
        suggested=suggested,
        working=working,
        set_number=next_set,
        drop_index=0,
    )
    plan_html = await _apply_week_plan_to_state(
        state,
        user_id=user_id,
        exercise_id=exercise_id,
        set_number=next_set,
        drop_index=0,
    )
    await state.set_state(WorkoutSG.weight)
    data = await state.get_data()

    async with SessionLocal() as session:
        exercise = await session.get(TemplateExercise, exercise_id)
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        ex_state = await _get_state(session, user.id, exercise_id)
        kb = await _weight_kb_from_data(exercise, ex_state, data)

    extra = now_line
    pr_line = format_pr_line(pr)
    if pr_line:
        extra += f"\n{ui.label_pr(pr_line)}"
    if note:
        extra += f"\n{ui.ICO_NOTE} Заметка: {note}"
    if plan_html:
        extra += f"\n\n{plan_html}"
    await callback.message.edit_text(
        f"{_ex_title(exercise.name, data, exercise)}\n{ui.label_target(target)}{loaded['hint']}{extra}"
        f"{rest_line(data)}\n\n{_set_prompt(data)}\nВыбери вес или напиши число:",
        reply_markup=kb,
    )
    await callback.answer()


@router.callback_query(WorkoutSG.difficulty, F.data == "wo:note")
async def note_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    await state.set_state(WorkoutSG.note)
    await callback.message.answer(
        "Короткая заметка к упражнению (хват, боль, нюанс).\n"
        "Пришли текст или «-» чтобы очистить."
    )
    await callback.answer()


@router.message(WorkoutSG.note)
async def note_save(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    text = (message.text or "").strip()
    data = await state.get_data()
    exercise_id = data.get("exercise_id")
    free = data.get("free_exercise") or {}
    exercise_name = free.get("name") or "Упражнение"
    note_val = None if text in {"-", "—", ""} else text[:200]
    cleared = note_val is None
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, message.from_user.id, message.from_user.full_name or "Athlete"
        )
        if exercise_id:
            ex = await session.get(TemplateExercise, exercise_id)
            if ex:
                exercise_name = ex.name
            ex_state = await _get_state(session, user.id, exercise_id)
            if ex_state is None:
                ex_state = UserExerciseState(user_id=user.id, exercise_id=exercise_id)
                session.add(ex_state)
            ex_state.note = note_val
        await log_exercise_note(
            session,
            user_id=user.id,
            exercise_name=exercise_name,
            text=note_val,
            cleared=cleared,
            exercise_id=exercise_id,
            session_id=data.get("session_id"),
        )
        await session.commit()
        uid = user.id
    await log_action(
        uid,
        "workout.note",
        detail=f"{exercise_name}: {'очищена' if cleared else (note_val or '')[:120]}",
        entity_type="exercise",
        entity_id=int(exercise_id) if exercise_id else None,
    )
    logged = data.get("logged") or []
    note_line = f"\nЗаметка: {note_val}" if note_val else "\nЗаметка очищена"
    await state.set_state(WorkoutSG.difficulty)
    await message.answer(
        f"Лог: {format_logged_parts(logged)}{note_line}\nКак в целом прошло упражнение?",
        reply_markup=difficulty_kb(),
    )


def _live_set_rows(parts: list[dict]) -> list[dict]:
    rows: list[dict] = []
    for p in parts:
        row: dict = {
            "n": int(p.get("set_number") or 0),
            "d": int(p.get("drop_index") or 0),
            "kg": p.get("weight"),
            "reps": p.get("reps"),
            "rpe": p.get("rpe"),
        }
        if p.get("planned_kg") is not None:
            row["pkg"] = p.get("planned_kg")
        if p.get("planned_reps") is not None:
            row["preps"] = p.get("planned_reps")
        if p.get("planned_rpe") is not None:
            row["prpe"] = p.get("planned_rpe")
        if p.get("plan_source"):
            row["psrc"] = p.get("plan_source")
        rows.append(row)
    return rows


@router.callback_query(F.data == "wo:coach")
async def workout_live_coach(callback: CallbackQuery, state: FSMContext) -> None:
    """Mid-set AI tip: technique + summary; keeps the workout keyboard intact."""
    if callback.from_user is None or callback.message is None:
        return

    current = await state.get_state()
    if current not in {
        WorkoutSG.weight.state,
        WorkoutSG.reps.state,
        WorkoutSG.after_set.state,
    }:
        await callback.answer(
            "Сессия тренировки сброшена (рестарт бота). Снова открой упражнение через «Тренировка».",
            show_alert=True,
        )
        return

    status = await get_nn_status(force=True)
    if status != NnStatus.online:
        await callback.answer("Нейросеть недоступна", show_alert=True)
        return

    from app.services.nn_client import live_cooldown_remaining

    # Cooldown uses DB user id — resolve after we have user
    data = await state.get_data()
    screen = "weight"
    if current == WorkoutSG.reps.state:
        screen = "reps"
    elif current == WorkoutSG.after_set.state:
        screen = "after_set"

    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        left = live_cooldown_remaining(user.id)
        if left > 0:
            await callback.answer(
                f"Подожди ещё {int(left)}с перед следующим советом",
                show_alert=True,
            )
            return
        exercise = await resolve_exercise(session, data)
        if not exercise:
            await callback.answer(
                "Нет данных упражнения — открой его заново с карты тренировки.",
                show_alert=True,
            )
            return

        name = exercise.name
        ex_id = getattr(exercise, "id", None) or data.get("exercise_id")
        machine_name = await _resolve_machine(
            session, name=name, exercise=exercise, data=data
        )
        pair_key = getattr(exercise, "superset_pair_key", None)
        target = (
            f"{exercise.target_sets}×{exercise.target_reps_min}-{exercise.target_reps_max}"
        )
        db_parts: list[dict] = []
        sid = data.get("session_id")
        if sid and ex_id is not None:
            result = await session.execute(
                select(WorkoutSession)
                .where(WorkoutSession.id == int(sid), WorkoutSession.user_id == user.id)
                .options(selectinload(WorkoutSession.sets))
            )
            ws = result.scalar_one_or_none()
            if ws:
                for s in sorted(
                    ws.sets, key=lambda row: (row.set_number or 0, row.drop_index or 0, row.id)
                ):
                    if s.exercise_id == ex_id or (
                        s.exercise_name and s.exercise_name == name
                    ):
                        db_parts.append(
                            {
                                "set_number": s.set_number,
                                "drop_index": s.drop_index,
                                "weight": s.weight,
                                "reps": s.reps,
                                "rpe": s.rpe_1_10,
                            }
                        )
        user_id = user.id

    logged = list(data.get("logged") or [])
    # Prefer in-progress FSM sets; fall back to already saved session sets
    series = logged if logged else db_parts
    live = {
        "exercise_id": ex_id,
        "exercise_name": name,
        "session_id": data.get("session_id"),
        "screen": screen,
        "current_set": int(data.get("current_set") or 1),
        "sets_done": _unique_set_count(series),
        "drop_index": int(data.get("drop_index") or 0),
        "target": target,
        "draft_weight": data.get("draft_weight"),
        "draft_reps": data.get("draft_reps"),
        "logged_sets": _live_set_rows(series),
        "saved_sets_in_session": _live_set_rows(db_parts) if logged and db_parts else None,
    }
    if machine_name:
        live["machine_name"] = machine_name
    if pair_key:
        live["superset_pair_key"] = pair_key
    # Prefer FSM blob; else load from DB so live_set sees card advice (anti-dup)
    week_plan = data.get("week_plan")
    if not week_plan and isinstance(ex_id, int):
        from app.services.week_plan import get_plan, plan_to_live_blob

        async with SessionLocal() as session:
            plan_row = await get_plan(session, user_id=user_id, exercise_id=ex_id)
            week_plan = plan_to_live_blob(plan_row)
    if week_plan:
        live["week_plan"] = week_plan
    live_suggest = data.get("live_suggest")
    if isinstance(live_suggest, dict) and live_suggest.get("kg") is not None:
        live["live_suggest"] = live_suggest
    if live["saved_sets_in_session"] is None:
        live.pop("saved_sets_in_session")

    await callback.answer()
    waiting = await callback.message.answer(
        f"{ui.ICO_NN} Совет по «{ui.esc(name)}», подход "
        f"{ui.b(str(live['current_set']))}…\n"
        "Можно продолжать лог — ответ придёт отдельным сообщением."
    )
    asyncio.create_task(
        run_coach_and_reply(
            bot=callback.bot,
            chat_id=callback.message.chat.id,
            user_id=user_id,
            kind="live_set",
            focus_session_id=data.get("session_id"),
            focus_exercise_id=ex_id if isinstance(ex_id, int) else None,
            focus_exercise_name=name,
            live=live,
            waiting_message=waiting,
            fsm_state=state,
        )
    )


@router.callback_query(WorkoutSG.weight, F.data.startswith("wo:w:"))
async def pick_weight(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.message is None or callback.from_user is None:
        return
    parts = callback.data.split(":")
    action = parts[2]

    data = await state.get_data()
    draft = float(data.get("draft_weight") or 20.0)

    if action == "custom":
        await callback.answer("Напиши вес числом в чат", show_alert=True)
        return

    if action == "+":
        draft += float(parts[3])
    elif action == "-":
        draft = max(0.0, draft - float(parts[3]))
    elif action == "=":
        draft = float(parts[3])

    await state.update_data(draft_weight=draft, last_action_at=touch_action_iso())
    data = await state.get_data()

    async with SessionLocal() as session:
        exercise = await resolve_exercise(session, data)
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        ex_state = None
        if data.get("exercise_id"):
            ex_state = await _get_state(session, user.id, data["exercise_id"])

        if action == "=":
            await state.set_state(WorkoutSG.reps)
            last_reps = ex_state.last_reps if ex_state else None
            await callback.message.edit_text(
                f"{_ex_title(exercise.name, data, exercise)}\n{_set_prompt(data)}\nВес: {draft:g} кг"
                f"{rest_line(data)}\nСколько повторений? (или напиши число)",
                reply_markup=await _reps_kb_from_data(exercise, data, last_reps),
            )
            await callback.answer()
            return

        await callback.message.edit_reply_markup(
            reply_markup=await _weight_kb_from_data(exercise, ex_state, data, draft)
        )
    await callback.answer(f"{draft:g} кг")


async def _apply_typed_weight(message: Message, state: FSMContext, weight: float) -> None:
    await state.update_data(draft_weight=weight, last_action_at=touch_action_iso())
    data = await state.get_data()

    async with SessionLocal() as session:
        exercise = await resolve_exercise(session, data)
        user = await get_or_create_user(
            session,
            message.from_user.id,
            message.from_user.full_name or "Athlete",
        )
        ex_state = None
        if data.get("exercise_id"):
            ex_state = await _get_state(session, user.id, data["exercise_id"])
        last_reps = ex_state.last_reps if ex_state else None

    await state.set_state(WorkoutSG.reps)
    await message.answer(
        f"{_set_prompt(data)}\nВес: {weight:g} кг{rest_line(data)}\n"
        f"Сколько повторений? (или напиши число)",
        reply_markup=await _reps_kb_from_data(exercise, data, last_reps),
    )


@router.message(WorkoutSG.weight)
async def typed_weight(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    try:
        weight = float((message.text or "").replace(",", ".").strip())
        if weight < 0 or weight > 500:
            raise ValueError
    except ValueError:
        await message.answer("Число кг, например 40 или 57.5")
        return
    await _apply_typed_weight(message, state, weight)


@router.message(WorkoutSG.custom_weight)
async def custom_weight(message: Message, state: FSMContext) -> None:
    """Legacy state — same as typed weight on the weight screen."""
    if message.from_user is None:
        return
    try:
        weight = float((message.text or "").replace(",", ".").strip())
        if weight < 0 or weight > 500:
            raise ValueError
    except ValueError:
        await message.answer("Число кг, например 40.")
        return
    await _apply_typed_weight(message, state, weight)


@router.callback_query(WorkoutSG.reps, F.data == "wo:r:custom")
async def custom_reps_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    await callback.answer("Напиши число повторений в чат", show_alert=True)


@router.message(WorkoutSG.reps)
async def typed_reps(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    try:
        reps = int((message.text or "").strip())
        if reps < 0 or reps > 200:
            raise ValueError
    except ValueError:
        await message.answer("Целое число повторений, например 11.")
        return
    await _append_reps_and_continue(
        message,
        state,
        reps,
        from_user_id=message.from_user.id,
        from_user_name=message.from_user.full_name or "Athlete",
    )


@router.message(WorkoutSG.custom_reps)
async def custom_reps(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    try:
        reps = int((message.text or "").strip())
        if reps < 0 or reps > 200:
            raise ValueError
    except ValueError:
        await message.answer("Целое число повторений, например 11.")
        return
    await _append_reps_and_continue(
        message,
        state,
        reps,
        from_user_id=message.from_user.id,
        from_user_name=message.from_user.full_name or "Athlete",
    )


@router.callback_query(WorkoutSG.reps, F.data.regexp(r"^wo:r:\d+$"))
async def pick_reps(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.message is None or callback.from_user is None:
        return
    reps = int(callback.data.split(":")[-1])
    await _append_reps_and_continue(
        callback.message,
        state,
        reps,
        edit=True,
        from_user_id=callback.from_user.id,
        from_user_name=callback.from_user.full_name or "Athlete",
    )
    await callback.answer()


async def _append_reps_and_continue(
    target: Message,
    state: FSMContext,
    reps: int,
    *,
    edit: bool = False,
    from_user_id: int | None = None,
    from_user_name: str = "Athlete",
) -> None:
    data = await state.get_data()
    logged = list(data.get("logged") or [])
    set_number = int(data.get("current_set") or 1)
    drop_index = int(data.get("drop_index") or 0)
    from app.services.week_plan import planned_target_from_fsm

    part: dict = {
        "set_number": set_number,
        "drop_index": drop_index,
        "weight": float(data.get("draft_weight") if data.get("draft_weight") is not None else 20.0),
        "reps": reps,
        "rpe": None,
    }
    planned = planned_target_from_fsm(
        data, set_number=set_number, drop_index=drop_index
    )
    if planned:
        part.update(planned)
    logged.append(part)
    updates: dict = {
        "logged": logged,
        "draft_reps": reps,
        "last_action_at": touch_action_iso(),
    }
    # Consume one-shot live tip after it was stamped onto this set
    if planned and planned.get("plan_source") == "live":
        updates["live_suggest"] = None
    await state.update_data(**updates)

    log_level = LogLevel.minimal
    if from_user_id is not None:
        async with SessionLocal() as session:
            user = await get_or_create_user(session, from_user_id, from_user_name)
            log_level = _user_log_level(user)

    if log_level == LogLevel.detailed:
        await state.set_state(WorkoutSG.set_rpe)
        text = f"RPE этого подхода (1–10):\n{format_logged_parts(logged)}"
        if edit:
            await target.edit_text(text, reply_markup=rpe_kb())
        else:
            await target.answer(text, reply_markup=rpe_kb())
        return

    await _show_after_set(target, state, edit=edit)


async def _show_after_set(target: Message, state: FSMContext, *, edit: bool = False) -> None:
    data = await state.get_data()
    logged = data.get("logged") or []
    await state.set_state(WorkoutSG.after_set)
    async with SessionLocal() as session:
        exercise = await resolve_exercise(session, data)
        target_sets = exercise.target_sets if exercise else 3
        name = exercise.name if exercise else "Упражнение"
        grip_label, grip_cb = await _resolve_grip_switch(session, data)

    pair_hint = ""
    if grip_label and grip_cb:
        pair_hint = "\nСуперсет: подход → партнёр → отдых → круг."
    text = (
        f"{_ex_title(name, data)}\n{format_logged_parts(logged)}"
        f"{rest_line(data)}{pair_hint}\n\nЧто дальше?"
    )
    kb = await _after_set_kb(
        target_sets,
        _unique_set_count(logged),
        grip_switch_label=grip_label,
        grip_switch_cb=grip_cb,
    )
    if edit:
        await target.edit_text(text, reply_markup=kb)
    else:
        await target.answer(text, reply_markup=kb)


@router.callback_query(WorkoutSG.set_rpe, F.data.startswith("wo:rpe:"))
async def pick_set_rpe(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.message is None:
        return
    raw = callback.data.split(":")[-1]
    data = await state.get_data()
    logged = list(data.get("logged") or [])
    if logged:
        if raw == "skip":
            logged[-1]["rpe"] = None
        else:
            logged[-1]["rpe"] = int(raw)
        await state.update_data(logged=logged)
    await _show_after_set(callback.message, state, edit=True)
    await callback.answer()


@router.callback_query(WorkoutSG.after_set, F.data.startswith("wo:grip:"))
async def switch_superset_grip(callback: CallbackQuery, state: FSMContext) -> None:
    """Flush current logged sets and jump to the paired exercise."""
    if callback.data is None or callback.message is None or callback.from_user is None:
        return
    partner_id = int(callback.data.split(":")[-1])
    await _flush_logged_and_open_partner(callback, state, partner_id)


@router.callback_query(WorkoutSG.after_set, F.data == "wo:more")
async def next_set(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None:
        return
    data = await state.get_data()
    # Old keyboards may still show «Ещё подход» on a pair — redirect to partner
    async with SessionLocal() as session:
        _label, grip_cb = await _resolve_grip_switch(session, data)
    if grip_cb:
        partner_id = int(grip_cb.rsplit(":", 1)[-1])
        await _flush_logged_and_open_partner(callback, state, partner_id)
        return

    logged = data.get("logged") or []
    max_logged = max((int(p["set_number"]) for p in logged), default=0)
    cur = int(data.get("current_set") or 0)
    next_no = max(max_logged, cur) + 1
    last_main = next(
        (p for p in reversed(logged) if int(p["drop_index"]) == 0),
        logged[-1] if logged else None,
    )
    fallback = float(last_main["weight"]) if last_main else float(data.get("draft_weight") or 20)
    fallback_reps = int(last_main["reps"]) if last_main else data.get("draft_reps")

    async with SessionLocal() as session:
        exercise = await resolve_exercise(session, data)
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        ex_state = None
        if data.get("exercise_id"):
            ex_state = await _get_state(session, user.id, data["exercise_id"])
        suggested = None
        working = None
        if ex_state:
            suggested = ex_state.suggested_weight or ex_state.working_weight
            working = ex_state.working_weight
        user_id = user.id
        name = exercise.name if exercise else "Упражнение"
        exercise_name = name

    await state.update_data(
        current_set=next_no, drop_index=0, last_action_at=touch_action_iso()
    )
    await _load_presets_into_state(
        state,
        user_id=user_id,
        exercise_id=data.get("exercise_id"),
        exercise_name=exercise_name,
        suggested=suggested,
        working=working,
        set_number=next_no,
        drop_index=0,
        fallback_weight=fallback,
        fallback_reps=fallback_reps,
        prefer_session=True,
    )
    plan_html = await _apply_week_plan_to_state(
        state,
        user_id=user_id,
        exercise_id=data.get("exercise_id"),
        set_number=next_no,
        drop_index=0,
    )
    await state.set_state(WorkoutSG.weight)
    data = await state.get_data()

    async with SessionLocal() as session:
        exercise = await resolve_exercise(session, data)
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        ex_state = None
        if data.get("exercise_id"):
            ex_state = await _get_state(session, user.id, data["exercise_id"])
        kb = await _weight_kb_from_data(exercise, ex_state, data)

    plan_bit = f"\n\n{plan_html}" if plan_html else ""
    await callback.message.edit_text(
        f"{_ex_title(name, data)}\n{format_logged_parts(logged)}{plan_bit}\n\n{_set_prompt(data)}"
        f"{rest_line(data)}\nВыбери вес или напиши число:",
        reply_markup=kb,
    )
    await callback.answer()


async def _flush_logged_and_open_partner(
    callback: CallbackQuery,
    state: FSMContext,
    partner_id: int,
) -> None:
    """Flush FSM logged sets (Difficulty.normal) and open the grip partner card."""
    if callback.message is None or callback.from_user is None:
        return
    data = await state.get_data()
    logged = list(data.get("logged") or [])
    if not logged:
        await callback.answer("Сначала запиши хотя бы один подход", show_alert=True)
        return

    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        exercise = await resolve_exercise(session, data)
        ws = await session.get(WorkoutSession, data.get("session_id"))
        partner = await session.get(TemplateExercise, partner_id)
        if not ws or not isinstance(exercise, TemplateExercise) or not partner:
            await callback.answer("Сессия потеряна", show_alert=True)
            return
        from app.services.forearm_superset_migrate import find_superset_partner

        expected = await find_superset_partner(session, exercise)
        if not expected or expected.id != partner.id:
            await callback.answer("Пара суперсета не найдена", show_alert=True)
            return

        difficulty = Difficulty.normal
        ex_id = exercise.id
        for part in logged:
            r = int(part["reps"])
            w = float(part["weight"])
            session.add(
                SessionSet(
                    session_id=ws.id,
                    exercise_id=ex_id,
                    exercise_name=exercise.name,
                    reps=r,
                    weight=w,
                    sets_count=1,
                    difficulty=difficulty,
                    volume=max(r, 1) * w,
                    set_number=int(part["set_number"]),
                    drop_index=int(part["drop_index"]),
                    rpe_1_10=part.get("rpe"),
                    planned_kg=part.get("planned_kg"),
                    planned_reps=part.get("planned_reps"),
                    planned_rpe=part.get("planned_rpe"),
                    plan_source=part.get("plan_source"),
                )
            )
        await upsert_archive(session, exercise.name, overwrite_targets=False)

        mains = [p for p in logged if int(p["drop_index"]) == 0]
        work = mains[-1] if mains else logged[-1]
        weight = float(work["weight"])
        reps = int(work["reps"])
        sets_count = _unique_set_count(logged)
        if ex_id:
            db_rows = (
                await session.execute(
                    select(SessionSet.set_number).where(
                        SessionSet.session_id == ws.id,
                        SessionSet.exercise_id == ex_id,
                        SessionSet.set_number > 0,
                    )
                )
            ).all()
            db_nums = {int(r[0]) for r in db_rows}
            fsm_nums = {int(p["set_number"]) for p in logged}
            sets_count = len(db_nums | fsm_nums) or sets_count
            ex_state = await _get_state(session, user.id, ex_id)
            if ex_state is None:
                ex_state = UserExerciseState(user_id=user.id, exercise_id=ex_id)
                session.add(ex_state)
            suggested, _note = suggest_next_weight(
                phase=user.phase,
                exercise=exercise,
                weight=weight,
                reps=reps,
                sets_count=sets_count,
                difficulty=difficulty,
                state=ex_state,
            )
            ex_state.working_weight = weight
            ex_state.suggested_weight = suggested
            ex_state.last_reps = reps if reps > 0 else None
            ex_state.last_sets = sets_count
            ex_state.last_difficulty = difficulty

        await session.commit()

        from_name = exercise.name
        await log_action(
            user.id,
            "workout.sets",
            detail=(
                f"{from_name} → {partner.name}: "
                f"{format_logged_parts(logged)} (суперсет)"
            )[:500],
            entity_type="session",
            entity_id=ws.id,
        )

        ex_state_p = await _get_state(session, user.id, partner.id)
        suggested_p = None
        working_p = None
        if ex_state_p:
            suggested_p = ex_state_p.suggested_weight or ex_state_p.working_weight
            working_p = ex_state_p.working_weight
        num_rows = (
            await session.execute(
                select(SessionSet.set_number).where(
                    SessionSet.session_id == ws.id,
                    SessionSet.exercise_id == partner.id,
                    SessionSet.set_number > 0,
                )
            )
        ).all()
        existing_nums = [int(r[0]) for r in num_rows]
        next_set = max(existing_nums) + 1 if existing_nums else 1
        machine_name = await _resolve_machine(
            session, name=partner.name, exercise=partner
        )
        target = (
            f"{partner.target_sets}×{partner.target_reps_min}-{partner.target_reps_max}"
        )
        pr = await exercise_personal_records(
            session,
            user.id,
            exercise_id=partner.id,
            exercise_name=partner.name,
        )
        partner_name = partner.name
        user_id = user.id
        # After commit ws.sets is expired — query partner log explicitly
        partner_set_rows = list(
            (
                await session.execute(
                    select(SessionSet)
                    .where(
                        SessionSet.session_id == ws.id,
                        SessionSet.exercise_id == partner.id,
                    )
                    .order_by(
                        SessionSet.set_number.asc(),
                        SessionSet.drop_index.asc(),
                        SessionSet.id.asc(),
                    )
                )
            )
            .scalars()
            .all()
        )
        partner_log = format_session_exercise(partner_set_rows)
        now_line = f"\n{ui.label_now(partner_log)}" if partner_log else ""

    await state.update_data(
        exercise_id=partner_id,
        free_exercise=None,
        draft_reps=None,
        logged=[],
        current_set=next_set,
        drop_index=0,
        last_action_at=touch_action_iso(),
        machine_name=machine_name,
        live_suggest=None,
    )
    loaded = await _load_presets_into_state(
        state,
        user_id=user_id,
        exercise_id=partner_id,
        exercise_name=partner_name,
        suggested=suggested_p,
        working=working_p,
        set_number=next_set,
        drop_index=0,
    )
    plan_html = await _apply_week_plan_to_state(
        state,
        user_id=user_id,
        exercise_id=partner_id,
        set_number=next_set,
        drop_index=0,
    )
    await state.set_state(WorkoutSG.weight)
    data = await state.get_data()
    async with SessionLocal() as session:
        partner = await session.get(TemplateExercise, partner_id)
        kb = await _weight_kb_from_data(partner, None, data)

    flush_note = f"{ui.ICO_DONE} {ui.b(from_name)}: {format_logged_parts(logged)}"
    extra = now_line
    pr_line = format_pr_line(pr)
    if pr_line:
        extra += f"\n{ui.label_pr(pr_line)}"
    if plan_html:
        extra += f"\n\n{plan_html}"
    await callback.message.edit_text(
        f"{flush_note}\n\n"
        f"{_ex_title(partner_name, data)}\n{ui.label_target(target)}"
        f"{loaded.get('hint') or ''}{extra}"
        f"{rest_line(data)}\n\n{_set_prompt(data)}\nВыбери вес или напиши число:",
        reply_markup=kb,
    )
    await callback.answer("Следующий хват")

@router.callback_query(WorkoutSG.after_set, F.data == "wo:drop")
async def drop_set(callback: CallbackQuery, state: FSMContext) -> None:
    """Start a drop segment on the same set_number with a lower weight."""
    if callback.message is None or callback.from_user is None:
        return
    data = await state.get_data()
    logged = data.get("logged") or []
    if not logged:
        await callback.answer("Сначала запиши подход", show_alert=True)
        return

    last = logged[-1]
    set_no = int(last["set_number"])
    same = [p for p in logged if int(p["set_number"]) == set_no]
    next_drop = max(int(p["drop_index"]) for p in same) + 1
    last_w = float(last["weight"])
    step = 2.5
    async with SessionLocal() as session:
        exercise = await resolve_exercise(session, data)
        if exercise and getattr(exercise, "weight_step", None):
            step = float(exercise.weight_step) or 2.5
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        ex_state = None
        if data.get("exercise_id"):
            ex_state = await _get_state(session, user.id, data["exercise_id"])
        suggested = ex_state.suggested_weight if ex_state else None
        working = ex_state.working_weight if ex_state else None
        user_id = user.id
        name = exercise.name if exercise else "Упражнение"
        exercise_name = name

    # Prefer lighter weight for the drop
    fallback = max(0.0, last_w - step)
    fallback_reps = int(last["reps"]) if last.get("reps") else data.get("draft_reps")

    await state.update_data(
        current_set=set_no,
        drop_index=next_drop,
        last_action_at=touch_action_iso(),
        ai_plan_kg=None,
        ai_plan_reps=None,
        ai_plan_rpe=None,
    )
    await _load_presets_into_state(
        state,
        user_id=user_id,
        exercise_id=data.get("exercise_id"),
        exercise_name=exercise_name,
        suggested=suggested,
        working=working,
        set_number=set_no,
        drop_index=next_drop,
        fallback_weight=fallback,
        fallback_reps=fallback_reps,
        prefer_session=True,
    )
    await state.set_state(WorkoutSG.weight)
    data = await state.get_data()

    async with SessionLocal() as session:
        exercise = await resolve_exercise(session, data)
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        ex_state = None
        if data.get("exercise_id"):
            ex_state = await _get_state(session, user.id, data["exercise_id"])
        kb = await _weight_kb_from_data(exercise, ex_state, data)

    await callback.message.edit_text(
        f"{_ex_title(name, data)}\n{format_logged_parts(logged)}\n\n{_set_prompt(data)}"
        f"{rest_line(data)}\nДроп — выбери вес или напиши число:",
        reply_markup=kb,
    )
    await callback.answer()


@router.callback_query(WorkoutSG.after_set, F.data == "wo:undo")
async def undo_segment(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None:
        return
    data = await state.get_data()
    logged = list(data.get("logged") or [])
    if not logged:
        await callback.answer("Нечего отменять")
        return
    last = logged.pop()
    await state.update_data(
        logged=logged,
        current_set=int(last["set_number"]),
        drop_index=int(last["drop_index"]),
        draft_weight=float(last["weight"]),
        last_action_at=touch_action_iso(),
    )
    if not logged:
        await state.set_state(WorkoutSG.weight)
        async with SessionLocal() as session:
            exercise = await resolve_exercise(session, data)
            user = await get_or_create_user(
                session, callback.from_user.id, callback.from_user.full_name or "Athlete"
            )
            ex_state = None
            if data.get("exercise_id"):
                ex_state = await _get_state(session, user.id, data["exercise_id"])
            data = await state.get_data()
            kb = await _weight_kb_from_data(exercise, ex_state, data, float(last["weight"]))
        await callback.message.edit_text(
            f"{_ex_title(exercise.name, data, exercise)}\n{_set_prompt(data)}{rest_line(data)}\nВыбери вес или напиши число:",
            reply_markup=kb,
        )
        await callback.answer("Отменил")
        return

    await state.set_state(WorkoutSG.after_set)
    async with SessionLocal() as session:
        exercise = await resolve_exercise(session, data)
        target_sets = exercise.target_sets if exercise else 3
        name = exercise.name if exercise else "Упражнение"
        grip_label, grip_cb = await _resolve_grip_switch(session, data)
    data = await state.get_data()
    pair_hint = ""
    if grip_label and grip_cb:
        pair_hint = "\nСуперсет: подход → партнёр → отдых → круг."
    await callback.message.edit_text(
        f"{_ex_title(name, data)}\n{format_logged_parts(logged)}"
        f"{rest_line(data)}{pair_hint}\n\nЧто дальше?",
        reply_markup=await _after_set_kb(
            target_sets,
            _unique_set_count(logged),
            grip_switch_label=grip_label,
            grip_switch_cb=grip_cb,
        ),
    )
    await callback.answer("Отменил")


@router.callback_query(WorkoutSG.after_set, F.data == "wo:exdone")
async def finish_exercise_ask(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    data = await state.get_data()
    logged = data.get("logged") or []
    if not logged:
        await callback.answer("Сначала запиши хотя бы один подход", show_alert=True)
        return
    await state.set_state(WorkoutSG.difficulty)
    await callback.message.edit_text(
        f"Лог: {format_logged_parts(logged)}\nКак в целом прошло упражнение?",
        reply_markup=difficulty_kb(),
    )
    await callback.answer()


@router.callback_query(WorkoutSG.difficulty, F.data.startswith("wo:d:"))
async def pick_difficulty(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.message is None or callback.from_user is None:
        return
    difficulty = Difficulty(callback.data.split(":")[-1])
    data = await state.get_data()
    logged = list(data.get("logged") or [])
    if not logged:
        await callback.answer("Пустой лог", show_alert=True)
        return

    mains = [p for p in logged if int(p["drop_index"]) == 0]
    work = mains[-1] if mains else logged[-1]
    weight = float(work["weight"])
    reps = int(work["reps"])
    sets_count = _unique_set_count(logged)

    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        exercise = await resolve_exercise(session, data)
        ws = await session.get(WorkoutSession, data["session_id"])
        if not ws or not exercise:
            await callback.answer("Сессия потеряна, начни заново", show_alert=True)
            await state.clear()
            return

        ex_id = getattr(exercise, "id", None)
        # Include already-saved sets in this session (resume mid-exercise)
        if ex_id is not None:
            db_rows = (
                await session.execute(
                    select(SessionSet.set_number).where(
                        SessionSet.session_id == ws.id,
                        SessionSet.exercise_id == ex_id,
                        SessionSet.set_number > 0,
                    )
                )
            ).all()
            db_nums = {int(r[0]) for r in db_rows}
            fsm_nums = {int(p["set_number"]) for p in logged}
            sets_count = len(db_nums | fsm_nums) or sets_count
        for part in logged:
            r = int(part["reps"])
            w = float(part["weight"])
            session.add(
                SessionSet(
                    session_id=ws.id,
                    exercise_id=ex_id,
                    exercise_name=exercise.name,
                    reps=r,
                    weight=w,
                    sets_count=1,
                    difficulty=difficulty,
                    volume=max(r, 1) * w,
                    set_number=int(part["set_number"]),
                    drop_index=int(part["drop_index"]),
                    rpe_1_10=part.get("rpe"),
                    planned_kg=part.get("planned_kg"),
                    planned_reps=part.get("planned_reps"),
                    planned_rpe=part.get("planned_rpe"),
                    plan_source=part.get("plan_source"),
                )
            )
        await upsert_archive(session, exercise.name, overwrite_targets=False)

        suggested = weight
        note = "без автопрогрессии"
        if ex_id:
            ex_state = await _get_state(session, user.id, ex_id)
            if ex_state is None:
                ex_state = UserExerciseState(user_id=user.id, exercise_id=ex_id)
                session.add(ex_state)
            suggested, note = suggest_next_weight(
                phase=user.phase,
                exercise=exercise,
                weight=weight,
                reps=reps,
                sets_count=sets_count,
                difficulty=difficulty,
                state=ex_state,
            )
            if difficulty in (Difficulty.hard, Difficulty.failure):
                ex_state.hard_streak = (ex_state.hard_streak or 0) + 1
            else:
                ex_state.hard_streak = 0
            ex_state.working_weight = weight
            ex_state.suggested_weight = suggested
            ex_state.last_reps = reps if reps > 0 else None
            ex_state.last_sets = sets_count
            ex_state.last_difficulty = difficulty

        await session.commit()

        await log_action(
            user.id,
            "workout.sets",
            detail=(
                f"{exercise.name}: {format_logged_parts(logged)} "
                f"{DIFFICULTY_LABELS[difficulty]}"
            )[:500],
            entity_type="session",
            entity_id=ws.id,
        )

        target_reps = int(getattr(exercise, "target_reps_min", None) or 10)
        level_res = await evaluate_logged_exercise(
            session,
            user,
            exercise_name=exercise.name,
            parts=logged,
            target_reps=target_reps,
        )
        level_text = format_level_feedback(level_res)

        result = await session.execute(
            select(WorkoutSession)
            .where(WorkoutSession.id == ws.id)
            .options(selectinload(WorkoutSession.sets))
        )
        ws = result.scalar_one()
        template = None
        if ws.template_id:
            template = await load_template_with_exercises(session, ws.template_id)

        summary = (
            f"{ui.ICO_DONE} Записал: {ui.b(exercise.name)}\n"
            f"{user.display_name or user.short_code} {format_logged_parts(logged)} {DIFFICULTY_LABELS[difficulty]}\n"
            f"Следующий вес: {suggested:g} кг ({note})\n\n"
            f"{level_text}"
        )

        await state.update_data(
            exercise_id=None,
            free_exercise=None,
            draft_weight=None,
            draft_reps=None,
            logged=[],
            current_set=1,
            drop_index=0,
            last_action_at=touch_action_iso(),
            live_suggest=None,
            week_plan=None,
            week_plan_html=None,
            ai_plan_kg=None,
            ai_plan_reps=None,
            ai_plan_rpe=None,
        )

        if template:
            await _show_session_map(
                callback.message,
                state,
                user_id=user.id,
                template=template,
                ws=ws,
                prefix=summary,
            )
        else:
            items = await list_archive(session)
            await state.set_state(WorkoutSG.pick_archive)
            await state.update_data(session_id=ws.id, free_session=True)
            await callback.message.edit_text(
                summary + "\n\nДобавь ещё из архива или закончи тренировку.",
                reply_markup=workout_archive_kb(items),
            )
            # Also need finish on archive screen - add finish to archive kb when in session
    await callback.answer("Сохранено")


@router.callback_query(F.data == "wo:back")
async def workout_back(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None:
        return
    current = await state.get_state()
    data = await state.get_data()

    if current == WorkoutSG.note.state:
        await state.set_state(WorkoutSG.difficulty)
        logged = data.get("logged") or []
        await callback.message.edit_text(
            f"Лог: {format_logged_parts(logged)}\nКак в целом прошло упражнение?",
            reply_markup=difficulty_kb(),
        )
    elif current == WorkoutSG.set_rpe.state:
        logged = list(data.get("logged") or [])
        if logged:
            logged.pop()
            await state.update_data(logged=logged)
        await state.set_state(WorkoutSG.reps)
        async with SessionLocal() as session:
            exercise = await resolve_exercise(session, data)
            user = await get_or_create_user(
                session, callback.from_user.id, callback.from_user.full_name or "Athlete"
            )
            ex_state = None
            if data.get("exercise_id"):
                ex_state = await _get_state(session, user.id, data["exercise_id"])
            last_reps = ex_state.last_reps if ex_state else None
        await callback.message.edit_text(
            f"{_ex_title(exercise.name, data, exercise)}\n{_set_prompt(data)}\n"
            f"Вес: {float(data.get('draft_weight') or 20):g} кг"
            f"{rest_line(data)}\nСколько повторений? (или напиши число)",
            reply_markup=await _reps_kb_from_data(exercise, data, last_reps),
        )
    elif current == WorkoutSG.difficulty.state:
        await _show_after_set(callback.message, state, edit=True)
    elif current in {WorkoutSG.reps.state, WorkoutSG.custom_reps.state}:
        await state.set_state(WorkoutSG.weight)
        async with SessionLocal() as session:
            exercise = await resolve_exercise(session, data)
            user = await get_or_create_user(
                session, callback.from_user.id, callback.from_user.full_name or "Athlete"
            )
            ex_state = None
            if data.get("exercise_id"):
                ex_state = await _get_state(session, user.id, data["exercise_id"])
            kb = await _weight_kb_from_data(
                exercise, ex_state, data, float(data.get("draft_weight") or 20)
            )
        await callback.message.edit_text(
            f"{_ex_title(exercise.name, data, exercise)}\n{_set_prompt(data)}{rest_line(data)}\nВыбери вес или напиши число:",
            reply_markup=kb,
        )
    elif current in {WorkoutSG.weight.state, WorkoutSG.custom_weight.state, WorkoutSG.after_set.state}:
        logged = data.get("logged") or []
        if logged and current != WorkoutSG.after_set.state:
            await state.set_state(WorkoutSG.after_set)
            async with SessionLocal() as session:
                exercise = await resolve_exercise(session, data)
                target_sets = exercise.target_sets if exercise else 3
                name = exercise.name if exercise else "Упражнение"
                grip_label, grip_cb = await _resolve_grip_switch(session, data)
            pair_hint = ""
            if grip_label and grip_cb:
                pair_hint = "\nСуперсет: подход → партнёр → отдых → круг."
            await callback.message.edit_text(
                f"{_ex_title(name, data)}\n{format_logged_parts(logged)}"
                f"{rest_line(data)}{pair_hint}\n\nЧто дальше?",
                reply_markup=await _after_set_kb(
                    target_sets,
                    _unique_set_count(logged),
                    grip_switch_label=grip_label,
                    grip_switch_cb=grip_cb,
                ),
            )
            await callback.answer()
            return
        async with SessionLocal() as session:
            user = await get_or_create_user(
                session, callback.from_user.id, callback.from_user.full_name or "Athlete"
            )
            result = await session.execute(
                select(WorkoutSession)
                .where(WorkoutSession.id == data["session_id"])
                .options(selectinload(WorkoutSession.sets))
            )
            ws = result.scalar_one_or_none()
            if ws and ws.template_id:
                template = await load_template_with_exercises(session, ws.template_id)
                await _show_session_map(
                    callback.message,
                    state,
                    user_id=user.id,
                    template=template,
                    ws=ws,
                )
            else:
                items = await list_archive(session)
                await state.set_state(WorkoutSG.pick_archive)
                await callback.message.edit_text(
                    "Свободная сессия — упражнение из архива:",
                    reply_markup=workout_archive_kb(items),
                )
    await callback.answer()


@router.callback_query(F.data == "wo:finish")
async def finish_workout(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None:
        return
    data = await state.get_data()
    session_id = data.get("session_id")
    if not session_id:
        await callback.answer("Нет активной сессии")
        return

    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        log_level = _user_log_level(user)
        ws = await session.get(WorkoutSession, session_id)
        if not ws:
            await callback.answer("Сессия не найдена", show_alert=True)
            await state.clear()
            return

    if log_level in (LogLevel.standard, LogLevel.detailed):
        await state.set_state(WorkoutSG.checkin_energy)
        await state.update_data(
            checkin_energy=None,
            checkin_sleep=None,
            checkin_pain=None,
        )
        await callback.message.edit_text(
            "Чекин перед финишем.\nЭнергия сегодня (1–5):",
            reply_markup=scale_1_5_kb("wo:chk:energy", skip_label=ui.BTN_CHECKIN_SKIP),
        )
        await callback.answer()
        return

    await _finalize_finished_session(callback, state)
    await callback.answer()


@router.callback_query(WorkoutSG.checkin_energy, F.data.startswith("wo:chk:energy:"))
async def checkin_energy(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.message is None:
        return
    raw = callback.data.split(":")[-1]
    if raw == "skip":
        await _finalize_finished_session(callback, state)
        await callback.answer()
        return
    await state.update_data(checkin_energy=int(raw))
    await state.set_state(WorkoutSG.checkin_sleep)
    await callback.message.edit_text(
        "Сон / восстановление (1–5):",
        reply_markup=scale_1_5_kb("wo:chk:sleep", skip_label=ui.BTN_SKIP),
    )
    await callback.answer()


@router.callback_query(WorkoutSG.checkin_sleep, F.data.startswith("wo:chk:sleep:"))
async def checkin_sleep(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.message is None:
        return
    raw = callback.data.split(":")[-1]
    if raw != "skip":
        await state.update_data(checkin_sleep=int(raw))
    await state.set_state(WorkoutSG.checkin_pain)
    await callback.message.edit_text(
        "Боль / дискомфорт (1–5, где 1 = нет):",
        reply_markup=scale_1_5_kb("wo:chk:pain", skip_label=ui.BTN_SKIP),
    )
    await callback.answer()


@router.callback_query(WorkoutSG.checkin_pain, F.data.startswith("wo:chk:pain:"))
async def checkin_pain(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.message is None:
        return
    raw = callback.data.split(":")[-1]
    if raw != "skip":
        await state.update_data(checkin_pain=int(raw))
    await _finalize_finished_session(callback, state)
    await callback.answer()


async def _finalize_finished_session(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None:
        return
    data = await state.get_data()
    session_id = data.get("session_id")
    if not session_id:
        await callback.message.answer("Нет активной сессии")
        return

    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        result = await session.execute(
            select(WorkoutSession)
            .where(WorkoutSession.id == session_id)
            .options(
                selectinload(WorkoutSession.sets),
                selectinload(WorkoutSession.user),
                selectinload(WorkoutSession.template),
            )
        )
        ws = result.scalar_one_or_none()
        if not ws:
            await state.clear()
            await callback.message.answer("Сессия не найдена")
            return
        ws.status = SessionStatus.finished
        ws.finished_at = utc_now()
        if data.get("checkin_energy") is not None:
            ws.energy_1_5 = int(data["checkin_energy"])
        if data.get("checkin_sleep") is not None:
            ws.sleep_1_5 = int(data["checkin_sleep"])
        if data.get("checkin_pain") is not None:
            ws.pain_1_5 = int(data["checkin_pain"])
        await session.commit()
        text = await build_personal_retrospective(session, ws)
        show_admin = can_open_admin(user)
        db_user_id = user.id
        finished_session_id = ws.id
        logged_sets_n = len(ws.sets or [])
        from app.services.ai_digests import wants_session_dm

        allow_session_dm = wants_session_dm(user)

    await log_action(
        db_user_id,
        "workout.finish",
        detail=f"session #{finished_session_id}",
        entity_type="session",
        entity_id=finished_session_id,
    )
    await state.clear()
    await callback.message.edit_text(text)
    await callback.message.answer(
        f"{ui.ICO_DONE} Готово. Сводка уйдёт в общий чат вечером.",
        reply_markup=main_menu(show_admin=show_admin),
    )
    # Optional LLM session feedback — only if there is something to review
    try:
        if (
            allow_session_dm
            and logged_sets_n > 0
            and await get_nn_status() == NnStatus.online
        ):
            asyncio.create_task(
                run_coach_and_reply(
                    bot=callback.bot,
                    chat_id=callback.message.chat.id,
                    user_id=db_user_id,
                    kind="session",
                    focus_session_id=finished_session_id,
                )
            )
    except Exception:
        pass


@router.callback_query(F.data == "wo:map")
async def workout_back_to_map(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None:
        return
    data = await state.get_data()
    session_id = data.get("session_id")
    template_id = data.get("template_id")
    if not session_id or not template_id:
        await callback.answer("Нет активной тренировки", show_alert=True)
        return
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        ws = await session.get(WorkoutSession, session_id)
        template = await load_template_with_exercises(session, template_id)
        if not ws or not template or ws.status != SessionStatus.active:
            await callback.answer("Сессия не найдена", show_alert=True)
            return
        await _show_session_map(
            callback.message,
            state,
            user_id=user.id,
            template=template,
            ws=ws,
        )
    await callback.answer()


@router.callback_query(F.data == "wo:reset")
async def reset_workout_ask(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    data = await state.get_data()
    if not data.get("session_id"):
        await callback.answer("Нет активной тренировки", show_alert=True)
        return
    await callback.message.edit_text(
        f"{ui.BTN_RESET_WORKOUT}\n\n"
        "Удалятся все подходы этой сессии. Прогресс станет 0.\n"
        "Шаблон и сама сессия останутся — можно логировать заново.\n"
        "Автовеса пересчитаются из оставшихся завершённых тренировок.",
        reply_markup=workout_reset_confirm_kb(),
    )
    await callback.answer()


@router.callback_query(F.data == "wo:resetok")
async def reset_workout_ok(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None:
        return
    data = await state.get_data()
    session_id = data.get("session_id")
    template_id = data.get("template_id")
    if not session_id:
        await callback.answer("Нет активной тренировки", show_alert=True)
        return

    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        ws = await session.get(WorkoutSession, session_id)
        if not ws or ws.user_id != user.id or ws.status != SessionStatus.active:
            await callback.answer("Сессия не найдена", show_alert=True)
            return
        from app.services.exercise_state import (
            exercise_ids_from_sets,
            rebuild_user_exercise_states,
        )

        existing_sets = list(
            (
                await session.execute(
                    select(SessionSet).where(SessionSet.session_id == session_id)
                )
            )
            .scalars()
            .all()
        )
        ex_ids = await exercise_ids_from_sets(existing_sets)
        sets_del = await session.execute(
            delete(SessionSet).where(SessionSet.session_id == session_id)
        )
        notes_del = await session.execute(
            delete(ExerciseNoteLog).where(ExerciseNoteLog.session_id == session_id)
        )
        await session.flush()
        await rebuild_user_exercise_states(session, user.id, ex_ids)
        await session.commit()
        deleted_sets = int(sets_del.rowcount or 0)
        deleted_notes = int(notes_del.rowcount or 0)

        await log_action(
            user.id,
            "workout.reset",
            detail=f"session #{session_id}: sets={deleted_sets}, notes={deleted_notes}",
            entity_type="session",
            entity_id=int(session_id),
        )

        # Clear in-progress exercise draft in FSM, keep session
        await state.update_data(
            exercise_id=None,
            exercise_name=None,
            draft_weight=None,
            draft_reps=None,
            logged=[],
            current_set=1,
            drop_index=0,
        )

        if template_id:
            template = await load_template_with_exercises(session, template_id)
            if template:
                await _show_session_map(
                    callback.message,
                    state,
                    user_id=user.id,
                    template=template,
                    ws=ws,
                    prefix=(
                        f"Тренировка сброшена "
                        f"(подходов: {deleted_sets}, заметок: {deleted_notes})."
                    ),
                )
                await callback.answer("Сброшено")
                return

        items = await list_archive(session)
        await state.set_state(WorkoutSG.pick_archive)
        await callback.message.edit_text(
            f"Тренировка сброшена (подходов: {deleted_sets}).\n"
            "Добавь упражнение из архива или закончи.",
            reply_markup=workout_archive_kb(items),
        )
    await callback.answer("Сброшено")


@router.callback_query(F.data == "wo:cancel")
async def cancel_workout(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None:
        return
    data = await state.get_data()
    session_id = data.get("session_id")
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        if session_id:
            result = await session.execute(
                select(WorkoutSession)
                .where(WorkoutSession.id == session_id)
                .options(selectinload(WorkoutSession.sets))
            )
            ws = result.scalar_one_or_none()
            if ws and ws.status == SessionStatus.active:
                # Hard-delete always (empty or with sets) so skipped data cannot
                # leak into AI notes_timeline / leftover state.
                from app.services.exercise_state import (
                    exercise_ids_from_sets,
                    rebuild_user_exercise_states,
                )

                ex_ids = await exercise_ids_from_sets(ws.sets or [])
                await session.execute(
                    delete(ExerciseNoteLog).where(
                        ExerciseNoteLog.session_id == session_id
                    )
                )
                had_sets = bool(ws.sets)
                await session.delete(ws)
                await session.flush()
                await rebuild_user_exercise_states(session, user.id, ex_ids)
                await session.commit()
                await log_action(
                    user.id,
                    "workout.skip",
                    detail=(
                        "отмена сессии с подходами"
                        if had_sets
                        else "отмена пустой сессии"
                    ),
                    entity_type="session",
                    entity_id=int(session_id),
                )
        show_admin = can_open_admin(user)
    await state.clear()
    await callback.message.edit_text(f"{ui.BTN_CANCEL} Тренировка отменена.")
    await callback.message.answer("Меню:", reply_markup=main_menu(show_admin=show_admin))
    await callback.answer()

