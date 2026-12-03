from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from aiogram import BaseMiddleware, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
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
    hold_timer_kb,
    as_last_confirm_kb,
    pin_weight_kb,
    difficulty_kb,
    main_menu,
    muscle_groups_kb,
    reps_kb,
    rpe_kb,
    scale_1_5_kb,
    weight_kb,
    workout_archive_kb,
    workout_exercise_kb,
    workout_free_session_kb,
    workout_mode_kb,
    workout_replace_confirm_kb,
    workout_replace_draft_kb,
    workout_replace_kb,
    workout_replace_matches_kb,
    workout_replace_menu_kb,
    workout_reset_confirm_kb,
    workout_templates_kb,
)
from app.services.archive import list_archive_visible, list_pool, name_key
from app.services.exercise_replace import (
    build_candidate,
    get_session_replacements,
    list_replace_candidates,
    preview_text,
    replacement_done_ids,
    set_session_replacement,
)
from app import ui_copy as ui
from app.services.history import (
    build_smart_presets,
    exercise_personal_records,
    format_pr_line,
)
from app.services.metrics_log import log_exercise_note
from app.services.progression import (
    DIFFICULTY_LABELS,
    duration_of,
    format_clock,
    format_duration,
    format_logged_parts,
    format_session_exercise,
    is_bodyweight,
    is_timed,
    suggest_next_duration,
    suggest_next_weight,
)
from app.services.recap import build_personal_retrospective
from app.services.reminders import WEEKDAY_NAMES, get_template_for_weekday
from app.services.coach_delivery import run_coach_and_reply
from app.services.nn_client import NnStatus, coach_button_visible, get_nn_status
from app.services.telegram_safe import safe_edit_text
from app.services.user_actions import log_action
from app.services.strength_levels import (
    best_parts_before_session,
    build_session_level_strips,
    evaluate_level,
    evaluate_logged_exercise,
    format_level_delta_block,
    get_standard,
)
from app.services.users import can_open_admin, get_or_create_user
from app.services.build_day import (
    create_day_template_from_session,
    format_build_day_notice,
    weekday_hashtag,
    weekday_title,
)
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

logger = logging.getLogger("gymflex.workout")

router = Router(name="workout")
router.message.filter(PrivateChat())
router.callback_query.filter(PrivateChat())


class _CancelLiveTimerMiddleware(BaseMiddleware):
    """Drop the hold/rest ticker when the athlete leaves that screen.

    Rest ± buttons keep the ticker; everything else cancels it first.
    """

    async def __call__(self, handler, event, data):
        raw = getattr(event, "data", None) or ""
        # ± keeps the rest clock. Leaving a superset also keeps it and
        # restarts the ticker from the same anchor inside the handler.
        if raw == "wo:ss:off" or (
            raw.startswith("wo:rest:") and raw.rsplit(":", 1)[-1] in {"+", "-", "noop"}
        ):
            return await handler(event, data)
        chat = getattr(event, "chat", None)
        if chat is None:
            message = getattr(event, "message", None)
            chat = getattr(message, "chat", None)
        user = getattr(event, "from_user", None)
        if chat is not None and user is not None:
            from app.services.live_timers import cancel as cancel_live

            await cancel_live(chat.id, user.id)
        return await handler(event, data)


router.message.middleware(_CancelLiveTimerMiddleware())
router.callback_query.middleware(_CancelLiveTimerMiddleware())


def _apply_set_window(
    data: dict,
    *,
    count_rest: bool,
    anchor_finish: bool,
) -> dict:
    """FSM fields for opening a set. Does not touch ``last_action_at``."""
    from app.services.rest import open_set_window

    return open_set_window(
        data,
        count_rest=count_rest,
        anchor_finish=anchor_finish,
    )


def _finish_stamp(data: dict, *, force: bool = False) -> dict:
    from app.services.rest import note_set_finished

    return note_set_finished(data, force=force)


async def _remember_next_set_started(session_id: int | None, started_iso: str | None) -> None:
    """Write next_set_started_at on the latest saved set of this session.

    Same-exercise sets also carry it on the FSM part and are rewritten on
    the next persist. Crossing to another exercise clears ``logged``, so
    the previous row has to be updated here. Old rows with no finish time
    are left NULL.
    """
    if not session_id or not started_iso:
        return
    from app.services.rest import to_naive_utc

    started = to_naive_utc(started_iso)
    if started is None:
        return
    async with SessionLocal() as session:
        row = (
            await session.execute(
                select(SessionSet)
                .where(SessionSet.session_id == int(session_id))
                .order_by(SessionSet.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if row is None or row.next_set_started_at is not None:
            return
        if row.set_finished_at is None:
            return
        row.next_set_started_at = started
        await session.commit()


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


async def _crew_has_templates(session, crew_id: int | None) -> bool:
    if not crew_id:
        return False
    row = (
        await session.execute(
            select(WorkoutTemplate.id)
            .where(WorkoutTemplate.crew_id == crew_id)
            .limit(1)
        )
    ).first()
    return row is not None


async def _list_crew_templates(session, crew_id: int | None) -> list[WorkoutTemplate]:
    if not crew_id:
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


async def _get_state(session, user_id: int, exercise_id: int) -> UserExerciseState | None:
    result = await session.execute(
        select(UserExerciseState).where(
            UserExerciseState.user_id == user_id,
            UserExerciseState.exercise_id == exercise_id,
        )
    )
    return result.scalar_one_or_none()


async def _visible_archive(session, user: User) -> list[ExerciseArchive]:
    """Shared + own personal + crew mates' personal."""
    from app.services.crew import fix_active_crew

    await fix_active_crew(session, user)
    return await list_archive_visible(
        session, viewer_user_id=user.id, crew_id=user.active_crew_id
    )


async def _mine_first_archive(session, user: User) -> list[ExerciseArchive]:
    """Mine first, then archive/crew — for free-session collapsible pool."""
    from app.services.crew import fix_active_crew

    await fix_active_crew(session, user)
    mine = await list_pool(
        session, viewer_user_id=user.id, crew_id=user.active_crew_id, scope="mine"
    )
    arch = await list_pool(
        session, viewer_user_id=user.id, crew_id=user.active_crew_id, scope="archive"
    )
    seen = {item.name_key for item in mine}
    out = list(mine)
    for item in arch:
        if item.name_key in seen:
            continue
        seen.add(item.name_key)
        out.append(item)
    return out


async def _session_exercise_note(
    session,
    *,
    user_id: int,
    exercise_id: int | None,
    session_id: int | None,
) -> str | None:
    """Note for this exercise in the current workout only (not sticky across days)."""
    if not session_id or not exercise_id:
        return None
    row = (
        await session.execute(
            select(ExerciseNoteLog)
            .where(
                ExerciseNoteLog.user_id == user_id,
                ExerciseNoteLog.exercise_id == exercise_id,
                ExerciseNoteLog.session_id == session_id,
            )
            .order_by(ExerciseNoteLog.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if not row or row.cleared:
        return None
    text = (row.text or "").strip()
    return text or None


async def _done_exercise_ids(ws: WorkoutSession) -> set[int]:
    done = {s.exercise_id for s in ws.sets if s.exercise_id is not None}
    done |= replacement_done_ids(ws)
    return done


def _replacement_names_by_slot(ws: WorkoutSession) -> dict[int, str]:
    out: dict[int, str] = {}
    for key, meta in get_session_replacements(ws).items():
        try:
            eid = int(key)
        except (TypeError, ValueError):
            continue
        name = (meta or {}).get("name")
        if name:
            out[eid] = str(name)
    return out


def _sets_for_exercise(
    ws: WorkoutSession,
    *,
    exercise_id: int | None = None,
    exercise_name: str | None = None,
) -> list:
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


def _logged_parts_from_sets(rows: list[SessionSet]) -> list[dict]:
    """Rebuild FSM `logged` from persisted SessionSet rows (resume mid-exercise)."""
    out: list[dict] = []
    for s in sorted(
        rows,
        key=lambda r: (int(r.set_number or 0), int(r.drop_index or 0), int(r.id or 0)),
    ):
        if int(s.set_number or 0) <= 0:
            continue
        part: dict = {
            "set_number": int(s.set_number or 0),
            "drop_index": int(s.drop_index or 0),
            "weight": float(s.weight or 0),
            "reps": int(s.reps or 0),
            "rpe": s.rpe_1_10,
        }
        if duration_of(s):
            part["duration_sec"] = duration_of(s)
        if s.planned_kg is not None:
            part["planned_kg"] = float(s.planned_kg)
        if s.planned_reps is not None:
            part["planned_reps"] = int(s.planned_reps)
        if s.planned_rpe is not None:
            part["planned_rpe"] = int(s.planned_rpe)
        if s.plan_source:
            part["plan_source"] = s.plan_source
        if getattr(s, "rest_sec", None) is not None:
            part["rest_sec"] = int(s.rest_sec)
        if getattr(s, "set_finished_at", None) is not None:
            part["set_finished_at"] = s.set_finished_at.isoformat()
        if getattr(s, "next_set_started_at", None) is not None:
            part["next_set_started_at"] = s.next_set_started_at.isoformat()
        out.append(part)
    return out


def _next_set_from_parts(parts: list[dict]) -> int:
    nums = [int(p["set_number"]) for p in parts if int(p.get("set_number") or 0) > 0]
    return (max(nums) + 1) if nums else 1


def _match_session_set(
    rows: list[SessionSet],
    *,
    set_number: int,
    drop_index: int,
) -> SessionSet | None:
    for s in rows:
        if int(s.set_number or 0) == set_number and int(s.drop_index or 0) == drop_index:
            return s
    return None


async def _load_exercise_set_rows(
    session,
    ws: WorkoutSession,
    *,
    exercise_id: int | None,
    exercise_name: str | None,
) -> list[SessionSet]:
    """Fresh DB rows for one exercise in a session (ws.sets may be stale)."""
    q = select(SessionSet).where(SessionSet.session_id == int(ws.id))
    if exercise_id is not None:
        q = q.where(SessionSet.exercise_id == int(exercise_id))
    rows = list((await session.execute(q)).scalars().all())
    if exercise_id is not None:
        return sorted(
            rows,
            key=lambda s: (int(s.set_number or 0), int(s.drop_index or 0), int(s.id or 0)),
        )
    key = name_key(exercise_name or "")
    matched = [s for s in rows if name_key(s.exercise_name or "") == key]
    return sorted(
        matched,
        key=lambda s: (int(s.set_number or 0), int(s.drop_index or 0), int(s.id or 0)),
    )


def _apply_part_to_row(
    row: SessionSet,
    part: dict,
    *,
    difficulty: Difficulty,
    exercise_id: int | None,
    exercise_name: str,
) -> None:
    dur = duration_of(part)
    r = 0 if dur else int(part["reps"])
    w = 0.0 if dur else float(part["weight"])
    row.exercise_id = exercise_id
    row.exercise_name = exercise_name
    row.reps = r
    row.weight = w
    row.duration_sec = dur
    row.sets_count = 1
    row.difficulty = difficulty
    row.volume = 0.0 if dur else max(r, 1) * w
    row.set_number = int(part["set_number"])
    row.drop_index = int(part["drop_index"])
    row.rpe_1_10 = part.get("rpe")
    row.planned_kg = part.get("planned_kg")
    row.planned_reps = part.get("planned_reps")
    row.planned_rpe = part.get("planned_rpe")
    row.plan_source = part.get("plan_source")
    if "rest_sec" in part:
        raw_rest = part.get("rest_sec")
        row.rest_sec = None if raw_rest is None else int(raw_rest)
    if "set_finished_at" in part:
        from app.services.rest import to_naive_utc

        row.set_finished_at = to_naive_utc(part.get("set_finished_at"))
    if "next_set_started_at" in part:
        from app.services.rest import to_naive_utc

        row.next_set_started_at = to_naive_utc(part.get("next_set_started_at"))


async def _upsert_logged_parts(
    session,
    ws: WorkoutSession,
    *,
    exercise_id: int | None,
    exercise_name: str,
    logged: list[dict],
    difficulty: Difficulty = Difficulty.normal,
) -> int:
    """Persist FSM logged parts to SessionSet (insert or update). Returns touched count."""
    if not logged:
        return 0
    existing = await _load_exercise_set_rows(
        session, ws, exercise_id=exercise_id, exercise_name=exercise_name
    )
    touched = 0
    for part in logged:
        sn = int(part["set_number"])
        di = int(part["drop_index"])
        row = _match_session_set(existing, set_number=sn, drop_index=di)
        if row is None:
            row = SessionSet(session_id=int(ws.id))
            session.add(row)
            existing.append(row)
        _apply_part_to_row(
            row,
            part,
            difficulty=difficulty,
            exercise_id=exercise_id,
            exercise_name=exercise_name,
        )
        touched += 1
    return touched


async def _set_exercise_difficulty(
    session,
    ws: WorkoutSession,
    *,
    exercise_id: int | None,
    exercise_name: str,
    difficulty: Difficulty,
) -> None:
    rows = await _load_exercise_set_rows(
        session, ws, exercise_id=exercise_id, exercise_name=exercise_name
    )
    for row in rows:
        row.difficulty = difficulty


async def _delete_logged_part(
    session,
    ws: WorkoutSession,
    *,
    exercise_id: int | None,
    exercise_name: str | None,
    set_number: int,
    drop_index: int,
) -> bool:
    rows = await _load_exercise_set_rows(
        session, ws, exercise_id=exercise_id, exercise_name=exercise_name
    )
    row = _match_session_set(rows, set_number=set_number, drop_index=drop_index)
    if row is None:
        return False
    await session.delete(row)
    return True


async def _persist_current_logged(
    state: FSMContext,
    *,
    difficulty: Difficulty = Difficulty.normal,
) -> None:
    """Write FSM `logged` to DB so mid-exercise progress survives exit/crash."""
    data = await state.get_data()
    logged = list(data.get("logged") or [])
    sid = data.get("session_id")
    if not logged or not sid:
        return
    async with SessionLocal() as session:
        ws = await session.get(WorkoutSession, int(sid))
        if not ws or ws.status != SessionStatus.active:
            return
        exercise = await resolve_exercise(session, data)
        if not exercise:
            return
        ex_id = getattr(exercise, "id", None)
        await _upsert_logged_parts(
            session,
            ws,
            exercise_id=ex_id,
            exercise_name=exercise.name,
            logged=logged,
            difficulty=difficulty,
        )
        await session.commit()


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
    # Map replacement-logged sets (exercise_id=None) onto original slots
    for slot_id, repl_name in _replacement_names_by_slot(ws).items():
        rows = _sets_for_exercise(ws, exercise_name=repl_name)
        if rows:
            by_id[slot_id] = rows
    out: dict[int, str] = {}
    for eid, rows in by_id.items():
        rows.sort(key=lambda s: (s.set_number or 0, s.drop_index or 0, s.id or 0))
        text = format_session_exercise(rows)
        if text:
            out[eid] = text
    return out


def _can_add_to_template(user: User, template: WorkoutTemplate) -> bool:
    """Admins edit only their own crew's program; superadmin — any."""
    if user.is_admin:
        return True
    if not getattr(user, "is_program_admin", False):
        return False
    return template.crew_id is not None and template.crew_id == user.active_crew_id


async def _session_map_payload(
    *,
    user_id: int,
    template: WorkoutTemplate,
    ws_id: int,
    state: FSMContext,
) -> tuple[str, InlineKeyboardMarkup, dict[int, list[str]]]:
    """Map text (no prefix), keyboard and crew marks shown in it."""
    from app.services.crew_presence import crew_positions

    async with SessionLocal() as session:
        result = await session.execute(
            select(WorkoutSession)
            .where(WorkoutSession.id == ws_id)
            .options(selectinload(WorkoutSession.sets))
        )
        fresh = result.scalar_one()
        done = await _done_exercise_ids(fresh)
        hints = await weight_hints_for_user(session, user_id, template.exercises)
        results = _session_results_by_exercise(fresh)
        replacements = _replacement_names_by_slot(fresh)
        user = await session.get(User, user_id)
        level_strips: list[str] = []
        if user is not None:
            level_strips = await build_session_level_strips(
                session,
                user,
                fresh,
                exercises=template.exercises,
            )
        can_add_program = user is not None and _can_add_to_template(user, template)
        try:
            marks = await crew_positions(
                session,
                state.storage,
                state.key.bot_id,
                viewer_user_id=user_id,
                template=template,
            )
        except Exception:
            logger.exception("crew_positions failed")
            marks = {}
    nxt = next_exercise_id(template.exercises, done)
    text = session_map_text(
        template.name,
        template.exercises,
        done,
        session_results=results,
        level_strips=level_strips or None,
        replacements=replacements,
    )
    kb = workout_exercise_kb(
        template.exercises,
        done,
        weight_hints=hints,
        session_results=results,
        next_id=nxt,
        started_ids=set(results.keys()),  # any logged sets → blue; next_id also blue
        can_reset=bool(done),
        can_add_program=can_add_program,
        crew_marks=marks,
    )
    return text, kb, marks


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
    text, kb, marks = await _session_map_payload(
        user_id=user_id, template=template, ws_id=ws.id, state=state
    )
    if prefix:
        text = f"{prefix}\n\n{text}"
    await state.set_state(WorkoutSG.pick_exercise)
    if edit:
        await message_or_cb_message.edit_text(text, reply_markup=kb)
        msg_id = message_or_cb_message.message_id
    else:
        sent = await message_or_cb_message.answer(text, reply_markup=kb)
        msg_id = sent.message_id
    await state.update_data(
        session_id=ws.id, template_id=template.id, map_msg_id=msg_id
    )
    _start_map_live(
        message_or_cb_message.bot,
        state,
        chat_id=message_or_cb_message.chat.id,
        message_id=msg_id,
        user_id=user_id,
        template_id=template.id,
        ws_id=ws.id,
        marks=marks,
    )


_MAP_LIVE_TASKS: dict[int, asyncio.Task] = {}
_MAP_LIVE_EVERY_S = 6
_MAP_LIVE_MAX_S = 90 * 60


def _start_map_live(
    bot,
    state: FSMContext,
    *,
    chat_id: int,
    message_id: int,
    user_id: int,
    template_id: int,
    ws_id: int,
    marks: dict[int, list[str]],
) -> None:
    """Keep crew codes on the open session map fresh while the user sits on it."""
    old = _MAP_LIVE_TASKS.pop(chat_id, None)
    if old is not None and not old.done():
        old.cancel()
    _MAP_LIVE_TASKS[chat_id] = asyncio.create_task(
        _map_live_loop(
            bot,
            state,
            chat_id=chat_id,
            message_id=message_id,
            user_id=user_id,
            template_id=template_id,
            ws_id=ws_id,
            marks=marks,
        )
    )


async def _map_live_loop(
    bot,
    state: FSMContext,
    *,
    chat_id: int,
    message_id: int,
    user_id: int,
    template_id: int,
    ws_id: int,
    marks: dict[int, list[str]],
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _MAP_LIVE_MAX_S
    try:
        while loop.time() < deadline:
            await asyncio.sleep(_MAP_LIVE_EVERY_S)
            if await state.get_state() != WorkoutSG.pick_exercise.state:
                return
            data = await state.get_data()
            if data.get("map_msg_id") != message_id or data.get("session_id") != ws_id:
                return
            async with SessionLocal() as session:
                ws = await session.get(WorkoutSession, ws_id)
                if ws is None or ws.status != SessionStatus.active:
                    return
                template = await load_template_with_exercises(session, template_id)
            if template is None:
                return
            _text, kb, fresh = await _session_map_payload(
                user_id=user_id, template=template, ws_id=ws_id, state=state
            )
            if fresh == marks:
                continue
            marks = fresh
            try:
                await bot.edit_message_reply_markup(
                    chat_id=chat_id, message_id=message_id, reply_markup=kb
                )
            except Exception as exc:
                if "not modified" not in str(exc):
                    logger.info("map live stop chat=%s: %s", chat_id, exc)
                    return
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.exception("map live loop failed chat=%s", chat_id)
    finally:
        if _MAP_LIVE_TASKS.get(chat_id) is asyncio.current_task():
            _MAP_LIVE_TASKS.pop(chat_id, None)


async def _free_session_entries(session, user: User, ws: WorkoutSession) -> list[dict]:
    """Unique logged free exercises → archive-backed map rows (order = first set)."""
    from app.services.archive import _any_archive_by_name

    order: list[str] = []
    names: dict[str, str] = {}
    for s in sorted(ws.sets or [], key=lambda row: (row.id or 0)):
        raw = (s.exercise_name or "").strip()
        if not raw:
            continue
        key = name_key(raw)
        if key in names:
            continue
        names[key] = raw
        order.append(key)

    visible = await _visible_archive(session, user)
    by_key = {item.name_key: item for item in visible}
    entries: list[dict] = []
    for key in order:
        name = names[key]
        arch = by_key.get(key) or await _any_archive_by_name(session, name)
        if arch is None:
            continue
        rows = _sets_for_exercise(ws, exercise_name=name)
        entries.append(
            {
                "archive_id": int(arch.id),
                "name": arch.name,
                "target_sets": int(arch.target_sets or 3),
                "target_reps_min": int(arch.target_reps_min or 8),
                "target_reps_max": int(arch.target_reps_max or 12),
                "result": format_session_exercise(rows),
            }
        )
    return entries


async def _show_free_session_map(
    message_or_cb_message,
    state: FSMContext,
    *,
    user_id: int,
    ws: WorkoutSession,
    prefix: str = "",
    edit: bool = True,
    archive_open: bool | None = None,
    archive_page: int | None = None,
) -> None:
    """Post-exercise card for free/build-day: blue done buttons + collapsible archive."""
    data = await state.get_data()
    is_build = bool(data.get("build_day")) or (ws.notes or "") == "build-day"
    if archive_open is None:
        archive_open = bool(data.get("free_arch_open"))
    if archive_page is None:
        archive_page = int(data.get("free_arch_page") or 0)

    async with SessionLocal() as session:
        result = await session.execute(
            select(WorkoutSession)
            .where(WorkoutSession.id == ws.id)
            .options(selectinload(WorkoutSession.sets))
        )
        fresh = result.scalar_one()
        user = await session.get(User, user_id)
        if user is None:
            return
        entries = await _free_session_entries(session, user, fresh)
        archive_items = await _mine_first_archive(session, user)
        level_strips = await build_session_level_strips(session, user, fresh)

    title = weekday_title(fresh.session_date.weekday()) if is_build else "Свободная"
    done_n = len(entries)
    lines = [
        f"{ui.ICO_MAP} {ui.b(title)}",
        f"Прогресс: {ui.b(f'{done_n}/{done_n}' if done_n else '0/0')}",
    ]
    if level_strips:
        lines.append("")
        lines.append("📡 <b>Уровни сегодня</b>")
        lines.extend(level_strips)
    text = "\n".join(lines)
    if prefix:
        text = f"{prefix}\n\n{text}"

    back = "wo:mode:back" if is_build else "wo:mode:other"
    kb = workout_free_session_kb(
        entries,
        archive_items=archive_items,
        archive_open=bool(archive_open),
        archive_page=int(archive_page or 0),
        can_reset=bool(entries),
        back_cb=back,
    )
    await state.set_state(WorkoutSG.pick_archive)
    await state.update_data(
        session_id=fresh.id,
        template_id=None,
        free_session=True,
        build_day=is_build,
        free_arch_open=bool(archive_open),
        free_arch_page=int(archive_page or 0),
    )
    if edit:
        await safe_edit_text(message_or_cb_message, text, reply_markup=kb)
    else:
        await message_or_cb_message.answer(text, reply_markup=kb)


def _unique_set_count(parts: list[dict]) -> int:
    return len({int(p["set_number"]) for p in parts}) if parts else 0


def _set_prompt(data: dict) -> str:
    set_no = int(data.get("current_set") or 1)
    drop = int(data.get("drop_index") or 0)
    return ui.label_set(set_no, drop)


def _bw_load_line(data: dict) -> str:
    return f"Свой вес · {_set_prompt(data)}"


def _reps_screen_text(exercise, data: dict, *, weight_line: str | None = None) -> str:
    title = _ex_title(exercise.name, data, exercise)
    rest = rest_line(data)
    if is_bodyweight(exercise):
        return (
            f"{title}\n{_bw_load_line(data)}{rest}\n"
            "Сколько повторений? (или напиши число)"
        )
    wline = weight_line or f"Вес: {float(data.get('draft_weight') or 20):g} кг"
    return (
        f"{title}\n{_set_prompt(data)}\n{wline}{rest}\n"
        "Сколько повторений? (или напиши число)"
    )


def _target_label(exercise) -> str:
    sets = int(getattr(exercise, "target_sets", None) or 3)
    lo = int(getattr(exercise, "target_reps_min", None) or 8)
    hi = int(getattr(exercise, "target_reps_max", None) or lo)
    if is_timed(exercise):
        if lo == hi:
            return f"{sets}×{lo} с"
        return f"{sets}×{lo}–{hi} с"
    return f"{sets}×{lo}-{hi}"


def _timed_presets(exercise, last_sec: int | None, difficulty: Difficulty | None, sets_done: int) -> tuple[list[int], str]:
    lo = int(getattr(exercise, "target_reps_min", None) or 30)
    hi = int(getattr(exercise, "target_reps_max", None) or max(lo, 60))
    values = [lo, hi, 30, 45, 60, 90]
    hint = ""
    if last_sec and int(last_sec) > 0:
        nxt, note = suggest_next_duration(
            exercise=exercise,
            last_duration=int(last_sec),
            difficulty=difficulty,
            sets_count=sets_done,
        )
        values.extend([int(last_sec), int(nxt)])
        hint = f"Дальше: {format_duration(nxt)} — {note}"
    uniq: list[int] = []
    seen: set[int] = set()
    for raw in values:
        sec = int(raw)
        if sec <= 0 or sec in seen or sec > 3600:
            continue
        seen.add(sec)
        uniq.append(sec)
        if len(uniq) >= 8:
            break
    return uniq, hint


def _hold_screen_text(header: str, data: dict, *, elapsed: int, hint: str, fixing: bool) -> str:
    if fixing:
        return (
            f"{header}\n\nПоследний подход: {format_logged_parts(data.get('logged') or [])}\n"
            "Новая длительность: напиши секунды или нажми готовое время."
        )
    lines = [
        header,
        "",
        _set_prompt(data),
        f"{ui.ICO_REST} {format_clock(elapsed)}",
    ]
    if hint:
        lines.append(hint)
    lines.append("Стоп записывает секунды. Можно нажать готовое время или написать число.")
    return "\n".join(lines)


async def _open_timed_hold(
    message: Message,
    state: FSMContext,
    *,
    exercise,
    tg_user_id: int,
    edit: bool,
    header: str,
    last_sec: int | None = None,
    difficulty: Difficulty | None = None,
    show_replace: bool = False,
    fixing: bool = False,
) -> None:
    """Show the hold clock (or the manual-fix prompt) for a timed exercise."""
    import time

    from app.services.live_timers import elapsed_seconds, start_ticker

    data = await state.get_data()
    logged = list(data.get("logged") or [])
    presets, hint = _timed_presets(
        exercise, last_sec, difficulty, _unique_set_count(logged)
    )
    await state.update_data(
        draft_weight=0.0,
        time_fix=bool(fixing),
        hold_started_at=None if fixing else datetime.now(timezone.utc).isoformat(),
    )
    await state.set_state(WorkoutSG.timed)
    data = await state.get_data()
    text = _hold_screen_text(header, data, elapsed=0, hint=hint, fixing=fixing)
    kb = hold_timer_kb(
        presets,
        show_fix=bool(logged) and not fixing,
        show_replace=show_replace and not fixing,
    )
    if edit:
        await message.edit_text(text, reply_markup=kb)
        sent = message
    else:
        sent = await message.answer(text, reply_markup=kb)
    if fixing or sent.chat is None:
        return
    started = time.time()
    box = {
        "kind": "hold",
        "started": started,
        "header": header,
        "hint": hint,
        "presets": presets,
        "show_fix": bool(logged),
        "show_replace": show_replace,
    }

    async def _render():
        fresh = await state.get_data()
        body = _hold_screen_text(
            box["header"],
            fresh,
            elapsed=elapsed_seconds(box["started"]),
            hint=box["hint"],
            fixing=False,
        )
        markup = hold_timer_kb(
            box["presets"],
            show_fix=box["show_fix"],
            show_replace=box["show_replace"],
        )
        return body, markup

    await start_ticker(
        message.bot,
        chat_id=sent.chat.id,
        user_id=tg_user_id,
        message_id=sent.message_id,
        kind="hold",
        box=box,
        render=_render,
    )


def _ex_title(name: str, data: dict | None = None, exercise=None) -> str:
    machine = None
    if exercise is not None:
        machine = getattr(exercise, "machine_name", None)
    if not machine and data:
        machine = data.get("machine_name")
    title = ui.label_exercise(name, machine)
    if data and data.get("replace_slot_name"):
        title = f"{title}\n(вместо {ui.esc(data['replace_slot_name'])})"
    return title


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
    """Week plan into FSM, then the pinned working weight overrides kg for main sets."""
    html_block = await _apply_week_plan_raw(
        state,
        user_id=user_id,
        exercise_id=exercise_id,
        set_number=set_number,
        drop_index=drop_index,
    )
    if not exercise_id or drop_index != 0:
        return html_block
    from app.services.working_weight import pinned_weights

    async with SessionLocal() as session:
        pinned = (await pinned_weights(session, user_id, [int(exercise_id)])).get(int(exercise_id))
    if pinned is None:
        return html_block
    data = await state.get_data()
    opts = [pinned] + [o for o in (data.get("smart_weight_options") or []) if o != pinned]
    await state.update_data(
        draft_weight=pinned,
        ai_plan_kg=pinned if data.get("ai_plan_kg") is not None else None,
        smart_weight_options=opts[:6],
    )
    return html_block


async def _apply_week_plan_raw(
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
    *,
    show_replace: bool = False,
):
    last_parts = data.get("last_parts") or []
    logged = data.get("logged") or []
    show_as_last = (
        bool(last_parts)
        and not logged
        and int(data.get("current_set") or 1) == 1
        and int(data.get("drop_index") or 0) == 0
    )
    return weight_kb(
        exercise,
        ex_state,
        draft if draft is not None else data.get("draft_weight"),
        weight_options=data.get("smart_weight_options"),
        show_coach=await coach_button_visible(),
        show_replace=show_replace,
        show_as_last=show_as_last,
        ai_kg=data.get("ai_plan_kg"),
        working_kg=data.get("last_working_kg"),
        show_pin=_can_pin(exercise, data),
    )


def _can_pin(exercise, data: dict) -> bool:
    """Working weight is per template exercise; not for swaps / free adds / bodyweight."""
    return (
        isinstance(exercise, TemplateExercise)
        and not exercise.bodyweight
        and not data.get("replace_archive_id")
        and not data.get("free_exercise")
        and int(data.get("drop_index") or 0) == 0
    )


async def _pin_context(callback: CallbackQuery, state: FSMContext):
    """(user, exercise, ex_state, data) for pin callbacks, or None after alerting."""
    data = await state.get_data()
    async with SessionLocal() as session:
        exercise = await resolve_exercise(session, data)
        if not _can_pin(exercise, data):
            await callback.answer(
                "Рабочий вес ставится только для упражнений программы", show_alert=True
            )
            return None
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        ex_state = await _get_state(session, user.id, exercise.id)
    return user, exercise, ex_state, data


async def _back_to_weight_kb(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    async with SessionLocal() as session:
        exercise = await resolve_exercise(session, data)
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        ex_state = await _get_state(session, user.id, exercise.id) if exercise else None
        kb = await _weight_kb_from_data(
            exercise, ex_state, data, show_replace=bool(data.get("pin_show_repl"))
        )
    await callback.message.edit_reply_markup(reply_markup=kb)


@router.callback_query(WorkoutSG.weight, F.data == "wo:pin")
async def pin_open(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None:
        return
    ctx = await _pin_context(callback, state)
    if ctx is None:
        return
    _user, exercise, ex_state, data = ctx
    from app.services.working_weight import pin_step

    pinned = ex_state.pinned_weight if ex_state else None
    value = float(pinned if pinned is not None else data.get("draft_weight") or 20)
    markup = callback.message.reply_markup
    had_repl = bool(markup) and any(
        b.callback_data == "wo:repl" for row in markup.inline_keyboard for b in row
    )
    await state.update_data(pin_show_repl=had_repl)
    await callback.message.edit_reply_markup(
        reply_markup=pin_weight_kb(value, pin_step(exercise), pinned=pinned)
    )
    await callback.answer(
        "Рабочий вес: ИИ не будет советовать рабочие подходы ниже или выше него. "
        "Подкрути ± и нажми ✅.",
        show_alert=True,
    )


@router.callback_query(WorkoutSG.weight, F.data.startswith("wo:pin:v:"))
async def pin_adjust(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None or callback.data is None:
        return
    ctx = await _pin_context(callback, state)
    if ctx is None:
        return
    _user, exercise, ex_state, _data = ctx
    from app.services.working_weight import pin_step

    value = max(0.0, float(callback.data.rsplit(":", 1)[-1]))
    await callback.message.edit_reply_markup(
        reply_markup=pin_weight_kb(
            value, pin_step(exercise), pinned=ex_state.pinned_weight if ex_state else None
        )
    )
    await callback.answer()


@router.callback_query(WorkoutSG.weight, F.data.startswith("wo:pin:set:"))
async def pin_save(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None or callback.data is None:
        return
    ctx = await _pin_context(callback, state)
    if ctx is None:
        return
    user, exercise, _ex_state, _data = ctx
    from app.services.working_weight import set_pinned_weight

    value = float(callback.data.rsplit(":", 1)[-1])
    if value <= 0:
        await callback.answer("Вес должен быть больше 0", show_alert=True)
        return
    async with SessionLocal() as session:
        ex = await session.get(TemplateExercise, exercise.id)
        await set_pinned_weight(session, user_id=user.id, exercise=ex, kg=value)
        await session.commit()
    await log_action(
        user.id, "exercise.pin", detail=f"{exercise.name}: {value:g} кг",
        entity_type="exercise", entity_id=exercise.id,
    )
    await state.update_data(draft_weight=value)
    await _back_to_weight_kb(callback, state)
    await callback.answer(f"{ui.ICO_PIN} Рабочий вес {value:g} кг сохранён")


@router.callback_query(WorkoutSG.weight, F.data == "wo:pin:clr")
async def pin_clear(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None:
        return
    ctx = await _pin_context(callback, state)
    if ctx is None:
        return
    user, exercise, _ex_state, _data = ctx
    from app.services.working_weight import set_pinned_weight

    async with SessionLocal() as session:
        ex = await session.get(TemplateExercise, exercise.id)
        await set_pinned_weight(session, user_id=user.id, exercise=ex, kg=None)
        await session.commit()
    await log_action(
        user.id, "exercise.pin", detail=f"{exercise.name}: сброшен",
        entity_type="exercise", entity_id=exercise.id,
    )
    await _back_to_weight_kb(callback, state)
    await callback.answer("Рабочий вес сброшен")


@router.callback_query(WorkoutSG.weight, F.data == "wo:pin:back")
async def pin_back(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None:
        return
    await _back_to_weight_kb(callback, state)
    await callback.answer()


async def _reps_kb_from_data(
    exercise,
    data: dict,
    last_reps: int | None = None,
    *,
    show_replace: bool = False,
):
    preferred = data.get("smart_default_reps")
    if preferred is None:
        preferred = last_reps
    return reps_kb(
        exercise.target_reps_min,
        exercise.target_reps_max,
        preferred,
        reps_options=data.get("smart_reps_options"),
        show_coach=await coach_button_visible(),
        show_replace=show_replace,
        ai_reps=data.get("ai_plan_reps"),
    )


def _can_show_replace(data: dict, *, has_slot_sets: bool = False) -> bool:
    """Replace only for template slots with no logged work yet."""
    if not data.get("exercise_id"):
        return False
    if data.get("replace_slot_id"):
        return False
    if data.get("logged"):
        return False
    if has_slot_sets:
        return False
    return True


async def _after_set_kb(
    target_sets: int,
    done_sets: int,
    *,
    grip_switch_label: str | None = None,
    grip_switch_cb: str | None = None,
    rest_label: str | None = None,
    show_time_fix: bool = False,
):
    return after_set_kb(
        target_sets,
        done_sets,
        show_coach=await coach_button_visible(),
        grip_switch_label=grip_switch_label,
        grip_switch_cb=grip_switch_cb,
        rest_label=rest_label,
        show_time_fix=show_time_fix,
    )


def _pair_hint(grip_label: str | None, grip_cb: str | None) -> str:
    if grip_label and grip_cb:
        return ui.superset_after_set_hint()
    return ""


async def _resolve_grip_switch(
    session, data: dict
) -> tuple[str | None, str | None]:
    """Return (button label, callback_data) for superset partner, if any.

    A→B (partner later in template): plain «→ партнёр».
    B→A (partner earlier): «→ партнёр · круг» — rest happens after the pair.

    ``superset_off`` in FSM hides the partner for the rest of this workout
    without clearing the program pair or the sets already logged.
    """
    from app.services.forearm_superset_migrate import find_superset_partner
    from app.services.workout_ui import superset_is_off

    exercise = await resolve_exercise(session, data)
    if not isinstance(exercise, TemplateExercise) or not exercise.id:
        return None, None
    if superset_is_off(data, getattr(exercise, "superset_pair_key", None)):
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

    # Last session working weight for the pin under AI draft on the keyboard
    last_working_kg = None
    if presets.last_parts:
        mains = [
            p
            for p in presets.last_parts
            if int(p.get("drop_index") or 0) == 0 and p.get("weight") is not None
        ]
        if mains:
            # Prefer the first main set of last session (typical working weight)
            last_working_kg = float(mains[0]["weight"])
        elif presets.last_parts[0].get("weight") is not None:
            last_working_kg = float(presets.last_parts[0]["weight"])
    if last_working_kg is None and working is not None:
        last_working_kg = float(working)

    await state.update_data(
        draft_weight=draft,
        smart_weight_options=weight_options,
        smart_reps_options=reps_options,
        smart_default_reps=default_reps,
        last_parts=presets.last_parts,
        last_pattern_text=presets.last_pattern_text,
        last_pattern_date=presets.last_date,
        last_working_kg=last_working_kg,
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
    await _start_workout_flow(message, state, prefer_today=False)


async def start_workout_from_deeplink(message: Message, state: FSMContext) -> None:
    """Deep-link ?start=workout — jump into today's template when scheduled."""
    await _start_workout_flow(message, state, prefer_today=True)


async def _start_workout_flow(
    message: Message, state: FSMContext, *, prefer_today: bool
) -> None:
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
    today_tpl = None

    async with SessionLocal() as session:
        from app.services.crew import fix_active_crew

        db_user = await get_or_create_user(
            session, message.from_user.id, message.from_user.full_name or "Athlete"
        )
        await fix_active_crew(session, db_user)
        await session.commit()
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
            is_build = (existing.notes or "") == "build-day"
            await state.update_data(
                session_id=existing.id,
                template_id=None,
                free_session=True,
                build_day=is_build,
            )
            if existing.sets:
                await _show_free_session_map(
                    message,
                    state,
                    user_id=db_user.id,
                    ws=existing,
                    prefix="Продолжаем тренировку:",
                    edit=False,
                    archive_open=False,
                )
                return
            await state.set_state(WorkoutSG.pick_archive)
            items = await _visible_archive(session, db_user)
            weekday = today.weekday()
            if is_build:
                hint = (
                    f"Сессия «{weekday_title(weekday)}» активна. "
                    f"Добавь упражнение или закончи — сохранится #{weekday_hashtag(weekday)}."
                )
            else:
                hint = "Свободная сессия активна. Добавь упражнение из архива или закончи."
            await message.answer(
                hint,
                reply_markup=workout_archive_kb(items, back_cb="wo:mode:back"),
            )
            return

        from app.services.rotation import MODE_ROTATION, today_view

        view = await today_view(
            session,
            user_id=db_user.id,
            crew_id=db_user.active_crew_id,
            on_date=today,
        )
        today_tpl = view.template

        if prefer_today and today_tpl:
            ws = WorkoutSession(
                user_id=db_user.id,
                template_id=today_tpl.id,
                session_date=today,
                status=SessionStatus.active,
                started_at=utc_now(),
            )
            session.add(ws)
            await session.commit()
            await session.refresh(ws)
            await log_action(
                db_user.id,
                "workout.start",
                detail=f"{today_tpl.name} (#{today_tpl.hashtag})",
                entity_type="session",
                entity_id=ws.id,
            )
            template = await load_template_with_exercises(session, today_tpl.id)
            await _show_session_map(
                message,
                state,
                user_id=db_user.id,
                template=template,
                ws=ws,
                prefix=f"Старт: {today_tpl.name} (#{today_tpl.hashtag})",
                edit=False,
            )
            return

        has_templates = await _crew_has_templates(session, db_user.active_crew_id)
        rotation_days = view.days if view.mode == MODE_ROTATION else None
        next_id = today_tpl.id if today_tpl and rotation_days else None

    await state.set_state(WorkoutSG.pick_mode)
    await state.update_data(session_date=today.isoformat())
    if view.mode == MODE_ROTATION:
        if today_tpl:
            hint = f"Следующая по ротации: {today_tpl.name}."
        else:
            hint = "Ротация: дни ещё не заданы."
    else:
        hint = (
            f"{ui.BTN_TODAY} по графику: {today_tpl.name}."
            if today_tpl
            else f"{ui.BTN_TODAY} {WEEKDAY_NAMES[weekday]} — в графике выходной."
        )
    await message.answer(
        f"{hint}\nМеню внизу всегда доступно.",
        reply_markup=main_menu(user=user),
    )
    await message.answer(
        "Как стартуем?"
        + (" Стрелка — следующий день, остальные можно выбрать вручную." if rotation_days else ""),
        reply_markup=workout_mode_kb(
            has_today=bool(today_tpl) and not rotation_days,
            has_templates=has_templates,
            rotation_days=rotation_days,
            next_template_id=next_id,
        ),
    )



@router.callback_query(F.data == "wo:mode:today")
@router.callback_query(WorkoutSG.pick_mode, F.data == "wo:mode:today")
async def workout_mode_today(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None:
        return
    settings = get_settings()
    today = datetime.now(ZoneInfo(settings.timezone)).date()
    weekday = today.weekday()
    async with SessionLocal() as session:
        from app.services.crew import fix_active_crew

        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        await fix_active_crew(session, user)
        await session.commit()
        from app.services.rotation import today_view

        view = await today_view(
            session, user_id=user.id, crew_id=user.active_crew_id, on_date=today
        )
        template = view.template
        if not template:
            await callback.answer(
                "Нет дня в ротации" if view.mode == "rotation" else "Сегодня нет дня в графике",
                show_alert=True,
            )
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


@router.callback_query(F.data == "wo:mode:newday")
@router.callback_query(WorkoutSG.pick_mode, F.data == "wo:mode:newday")
async def workout_mode_new_day(callback: CallbackQuery, state: FSMContext) -> None:
    """Новый день: empty session → log from archive → template on finish."""
    if callback.message is None or callback.from_user is None:
        return
    settings = get_settings()
    today = datetime.now(ZoneInfo(settings.timezone)).date()
    weekday = today.weekday()
    day_title = weekday_title(weekday)
    tag = weekday_hashtag(weekday)
    async with SessionLocal() as session:
        from app.services.crew import fix_active_crew

        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        await fix_active_crew(session, user)
        await session.commit()
        existing = await _active_session(session, user.id)
        if existing and not existing.template_id:
            ws = existing
            if (ws.notes or "") != "build-day":
                ws.notes = "build-day"
                await session.commit()
        else:
            if existing and existing.template_id:
                await callback.answer(
                    "Сначала закончи или сбрось текущую тренировку",
                    show_alert=True,
                )
                return
            ws = WorkoutSession(
                user_id=user.id,
                template_id=None,
                session_date=today,
                status=SessionStatus.active,
                notes="build-day",
                started_at=utc_now(),
            )
            session.add(ws)
            await session.commit()
            await session.refresh(ws)
            await log_action(
                user.id,
                "workout.start",
                detail=f"новый день → {day_title}",
                entity_type="session",
                entity_id=ws.id,
            )
        items = await _visible_archive(session, user)
        ws_id = ws.id
    await state.set_state(WorkoutSG.pick_archive)
    await state.update_data(
        session_id=ws_id,
        template_id=None,
        free_session=True,
        build_day=True,
    )
    await callback.message.edit_text(
        f"{ui.BTN_MODE_NEW_DAY}\n"
        f"Добавляй упражнения по ходу — в конце сохранится день "
        f"«{day_title}» (#{tag}).\n"
        "Быстрее всего: сразу пришли фото тренажёра.\n\n"
        "Выбери упражнение:",
        reply_markup=workout_archive_kb(items, back_cb="wo:mode:back"),
    )
    await callback.answer()


@router.callback_query(F.data == "wo:mode:free")
@router.callback_query(WorkoutSG.pick_mode, F.data == "wo:mode:free")
async def workout_mode_free(callback: CallbackQuery, state: FSMContext) -> None:
    """Свободная: лог из архива без создания дня в программе (планка в выходной и т.п.)."""
    if callback.message is None or callback.from_user is None:
        return
    settings = get_settings()
    today = datetime.now(ZoneInfo(settings.timezone)).date()
    async with SessionLocal() as session:
        from app.services.crew import fix_active_crew

        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        await fix_active_crew(session, user)
        await session.commit()
        existing = await _active_session(session, user.id)
        if existing and not existing.template_id:
            ws = existing
            # Don't upgrade a free session into build-day when opening free mode
            if (ws.notes or "") == "build-day":
                await callback.answer(
                    "Уже идёт регулярная тренировка — закончи или сбрось, "
                    "либо продолжай добавлять упражнения",
                    show_alert=True,
                )
                items = await _visible_archive(session, user)
                await state.set_state(WorkoutSG.pick_archive)
                await state.update_data(
                    session_id=ws.id,
                    template_id=None,
                    free_session=True,
                    build_day=True,
                )
                await callback.message.edit_text(
                    f"Продолжаем «{ui.BTN_MODE_NEW_DAY}». Добавь упражнение или закончи:",
                    reply_markup=workout_archive_kb(items, back_cb="wo:mode:back"),
                )
                return
        else:
            if existing and existing.template_id:
                await callback.answer(
                    "Сначала закончи или сбрось текущую тренировку",
                    show_alert=True,
                )
                return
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
                detail="свободная",
                entity_type="session",
                entity_id=ws.id,
            )
        items = await _visible_archive(session, user)
        ws_id = ws.id
    await state.set_state(WorkoutSG.pick_archive)
    await state.update_data(
        session_id=ws_id,
        template_id=None,
        free_session=True,
        build_day=False,
    )
    await callback.message.edit_text(
        f"{ui.BTN_MODE_FREE}\n"
        "Просто лог — в программу не сохранится.\n"
        "Быстрее всего: сразу пришли фото тренажёра.\n\n"
        "Выбери упражнение:",
        reply_markup=workout_archive_kb(items, back_cb="wo:mode:back"),
    )
    await callback.answer()


@router.callback_query(F.data == "wo:mode:other")
@router.callback_query(WorkoutSG.pick_mode, F.data == "wo:mode:other")
async def workout_mode_other(callback: CallbackQuery, state: FSMContext) -> None:
    """Train from an existing crew day (no auto-create on finish)."""
    if callback.message is None or callback.from_user is None:
        return
    async with SessionLocal() as session:
        from app.services.crew import fix_active_crew

        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        await fix_active_crew(session, user)
        await session.commit()
        templates = await _list_crew_templates(session, user.active_crew_id)
    await state.set_state(WorkoutSG.pick_template)
    await state.update_data(build_day=False)
    await callback.message.edit_text(
        f"{ui.BTN_MODE_OTHER} — выбери день программы или упражнение из архива:",
        reply_markup=workout_templates_kb(templates),
    )
    await callback.answer()


@router.callback_query(WorkoutSG.pick_mode, F.data == "wo:mode:back")
@router.callback_query(WorkoutSG.pick_template, F.data == "wo:mode:back")
@router.callback_query(WorkoutSG.pick_archive, F.data == "wo:mode:back")
async def workout_mode_back(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None:
        return
    settings = get_settings()
    today = datetime.now(ZoneInfo(settings.timezone)).date()
    weekday = today.weekday()
    async with SessionLocal() as session:
        from app.services.crew import fix_active_crew

        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        await fix_active_crew(session, user)
        await session.commit()
        from app.services.rotation import MODE_ROTATION, today_view

        view = await today_view(
            session, user_id=user.id, crew_id=user.active_crew_id, on_date=today
        )
        today_tpl = view.template
        has_templates = await _crew_has_templates(session, user.active_crew_id)
        rotation_days = view.days if view.mode == MODE_ROTATION else None
        next_id = today_tpl.id if today_tpl and rotation_days else None
        # Drop empty build-day session if user backs out with no sets
        data = await state.get_data()
        sid = data.get("session_id")
        if sid and data.get("build_day"):
            result = await session.execute(
                select(WorkoutSession)
                .where(WorkoutSession.id == sid)
                .options(selectinload(WorkoutSession.sets))
            )
            ws = result.scalar_one_or_none()
            if (
                ws
                and ws.status == SessionStatus.active
                and not ws.template_id
                and not ws.sets
            ):
                ws.status = SessionStatus.skipped
                await session.commit()
    await state.set_state(WorkoutSG.pick_mode)
    await state.update_data(session_id=None, build_day=False, free_session=False)
    if view.mode == "rotation":
        hint = (
            f"Следующая по ротации: {today_tpl.name}."
            if today_tpl
            else "Ротация: дни ещё не заданы."
        )
    else:
        hint = (
            f"{ui.BTN_TODAY} по графику: {today_tpl.name}."
            if today_tpl
            else f"{ui.BTN_TODAY} {WEEKDAY_NAMES[weekday]} — в графике выходной."
        )
    await callback.message.edit_text(
        f"{hint}\nКак стартуем?",
        reply_markup=workout_mode_kb(
            has_today=bool(today_tpl) and not rotation_days,
            has_templates=has_templates,
            rotation_days=rotation_days,
            next_template_id=next_id,
        ),
    )
    await callback.answer()


async def start_crew_template(
    message: Message,
    state: FSMContext,
    *,
    telegram_id: int,
    full_name: str,
    template_id: int,
    edit: bool = True,
) -> str | None:
    """Start a program-day session. Returns an error string, or None on success."""
    settings = get_settings()
    today = datetime.now(ZoneInfo(settings.timezone)).date()
    async with SessionLocal() as session:
        from app.services.crew import fix_active_crew

        user = await get_or_create_user(session, telegram_id, full_name)
        await fix_active_crew(session, user)
        await session.commit()
        existing = await _active_session(session, user.id)
        if existing is not None:
            return "Сначала закончи текущую тренировку."
        template = await load_template_with_exercises(session, template_id)
        if not template or (
            user.active_crew_id is None
            or getattr(template, "crew_id", None) != user.active_crew_id
        ):
            return "Этот день не из твоей программы."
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
        await _show_session_map(
            message,
            state,
            user_id=user.id,
            template=template,
            ws=ws,
            prefix=f"Старт: {template.name} (#{template.hashtag})",
            edit=edit,
        )
    return None


@router.callback_query(F.data.startswith("wo:rot:"))
async def workout_rotation_pick(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None or callback.data is None:
        return
    try:
        template_id = int(callback.data.rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Ошибка", show_alert=True)
        return
    err = await start_crew_template(
        callback.message,
        state,
        telegram_id=callback.from_user.id,
        full_name=callback.from_user.full_name or "Athlete",
        template_id=template_id,
        edit=True,
    )
    if err:
        await callback.answer(err, show_alert=True)
        return
    await callback.answer()


@router.callback_query(WorkoutSG.pick_template, F.data.startswith("wo:tpl:"))
async def workout_pick_template(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None or callback.data is None:
        return
    template_id = int(callback.data.split(":")[-1])
    settings = get_settings()
    today = datetime.now(ZoneInfo(settings.timezone)).date()
    async with SessionLocal() as session:
        from app.services.crew import fix_active_crew

        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        await fix_active_crew(session, user)
        template = await load_template_with_exercises(session, template_id)
        if not template or (
            user.active_crew_id is None
            or getattr(template, "crew_id", None) != user.active_crew_id
        ):
            await callback.answer("Шаблон не из твоей тусовки", show_alert=True)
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
    if callback.message is None or callback.from_user is None:
        return
    page = 0
    if callback.data and callback.data.startswith("wo:archp:"):
        page = int(callback.data.split(":")[-1])
    data = await state.get_data()
    back = "wo:mode:back" if data.get("build_day") else "wo:mode:other"
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        items = await _visible_archive(session, user)
    await state.set_state(WorkoutSG.pick_archive)
    await callback.message.edit_text(
        "Упражнение из архива:",
        reply_markup=workout_archive_kb(items, page=page, back_cb=back),
    )
    await callback.answer()


@router.callback_query(F.data == "wo:freemap")
@router.callback_query(F.data.startswith("wo:freearch:"))
async def free_session_map_nav(callback: CallbackQuery, state: FSMContext) -> None:
    """Toggle/paginate collapsible archive on free-session card."""
    if callback.message is None or callback.from_user is None:
        return
    data = await state.get_data()
    sid = data.get("session_id")
    if not sid:
        await callback.answer("Нет активной тренировки", show_alert=True)
        return
    archive_open = bool(data.get("free_arch_open"))
    archive_page = int(data.get("free_arch_page") or 0)
    raw = callback.data or "wo:freemap"
    if raw.startswith("wo:freearch:"):
        token = raw.split(":")[-1]
        if token == "close":
            archive_open = False
        else:
            archive_open = True
            try:
                archive_page = int(token)
            except ValueError:
                archive_page = 0
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        result = await session.execute(
            select(WorkoutSession)
            .where(WorkoutSession.id == sid)
            .options(selectinload(WorkoutSession.sets))
        )
        ws = result.scalar_one_or_none()
        if not ws or ws.status != SessionStatus.active:
            await callback.answer("Сессия не найдена", show_alert=True)
            return
        if not (ws.sets or []):
            items = await _visible_archive(session, user)
            back = "wo:mode:back" if data.get("build_day") else "wo:mode:other"
            await state.set_state(WorkoutSG.pick_archive)
            await callback.message.edit_text(
                "Свободная сессия — упражнение из архива:",
                reply_markup=workout_archive_kb(items, back_cb=back),
            )
            await callback.answer()
            return
        await _show_free_session_map(
            callback.message,
            state,
            user_id=user.id,
            ws=ws,
            archive_open=archive_open,
            archive_page=archive_page,
        )
    await callback.answer()


@router.callback_query(WorkoutSG.pick_archive, F.data.startswith("wo:freex:"))
@router.callback_query(F.data.startswith("wo:freex:"))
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
            result = await session.execute(
                select(WorkoutSession)
                .where(WorkoutSession.id == sid)
                .options(selectinload(WorkoutSession.sets))
            )
            ws = result.scalar_one_or_none()
            if ws is None:
                await callback.answer("Сессия потеряна, начни заново", show_alert=True)
                return
        else:
            data_pre = await state.get_data()
            notes = "build-day" if data_pre.get("build_day") else "free-archive"
            ws = WorkoutSession(
                user_id=user.id,
                template_id=None,
                session_date=today,
                status=SessionStatus.active,
                notes=notes,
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
            "bodyweight": bool(getattr(item, "bodyweight", False)) and not bool(getattr(item, "timed", False)),
            "timed": bool(getattr(item, "timed", False)),
        }
        machine_name = await _resolve_machine(
            session, name=item.name, exercise=item
        )
        free["machine_name"] = machine_name
        prior_rows = _sets_for_exercise(ws, exercise_name=item.name)
        logged_prior = _logged_parts_from_sets(prior_rows)
        next_set = _next_set_from_parts(logged_prior)
        now_line = _current_session_log_line(ws, exercise_name=item.name)
        opening = {
            "session_id": ws.id,
            "template_id": ws.template_id,
            "exercise_id": None,
            "free_exercise": free,
            "free_session": True,
            "draft_reps": None,
            "logged": logged_prior,
            "current_set": next_set,
            "drop_index": 0,
            "last_action_at": touch_action_iso(),
            "machine_name": machine_name,
            "live_suggest": None,
        }
        if not logged_prior:
            window = _apply_set_window(
                data,
                count_rest=True,
                anchor_finish=not free["timed"],
            )
            window.pop("logged", None)
            opening.update(window)
        await state.update_data(**opening)
        if not logged_prior:
            await _remember_next_set_started(ws.id, opening.get("set_started_at"))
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
        set_number=next_set,
        drop_index=0,
    )
    data = await state.get_data()
    if logged_prior:
        await _show_after_set(callback.message, state, edit=True)
        await callback.answer(f"Продолжаем с подхода {next_set}")
        return
    async with SessionLocal() as session:
        exercise = await resolve_exercise(session, data)
        if is_timed(exercise):
            header = (
                f"{_ex_title(exercise_name, data)}\n{ui.label_target(_target_label(exercise))}"
                f"{loaded['hint']}{now_line}"
            )
            await _open_timed_hold(
                callback.message,
                state,
                exercise=exercise,
                tg_user_id=callback.from_user.id,
                edit=True,
                header=header,
            )
            await callback.answer()
            return
        if is_bodyweight(exercise):
            await state.update_data(draft_weight=0.0)
            await state.set_state(WorkoutSG.reps)
            data = await state.get_data()
            kb = await _reps_kb_from_data(exercise, data, None)
            target = f"{free['target_sets']}×{free['target_reps_min']}-{free['target_reps_max']}"
            await callback.message.edit_text(
                f"{_ex_title(exercise_name, data)}\n{ui.label_target(target)}{loaded['hint']}"
                f"{now_line}{rest_line(data)}\n\n{_bw_load_line(data)}\n"
                "Сколько повторений? (или напиши число)",
                reply_markup=kb,
            )
            await callback.answer()
            return
        kb = await _weight_kb_from_data(exercise, None, data)
    await state.set_state(WorkoutSG.weight)
    target = f"{free['target_sets']}×{free['target_reps_min']}-{free['target_reps_max']}"
    await callback.message.edit_text(
        f"{_ex_title(exercise_name, data)}\n{ui.label_target(target)}{loaded['hint']}"
        f"{now_line}{rest_line(data)}\n\n{_set_prompt(data)}\nВыбери вес или напиши число:",
        reply_markup=kb,
    )
    await callback.answer()


@router.callback_query(WorkoutSG.pick_exercise, F.data.startswith("wo:ex:"))
async def pick_exercise(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.from_user is None or callback.message is None:
        return
    exercise_id = int(callback.data.split(":")[-1])
    await _open_template_exercise_card(callback, state, exercise_id)


async def _open_template_exercise_card(
    callback: CallbackQuery,
    state: FSMContext,
    exercise_id: int,
    *,
    toast: str | None = None,
) -> None:
    """Open weight/reps card for a template exercise (also used by replace Back)."""
    if callback.from_user is None or callback.message is None:
        return

    async with SessionLocal() as session:
        exercise = await session.get(TemplateExercise, exercise_id)
        if not exercise:
            await callback.answer("Упражнение удалено", show_alert=True)
            return
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        ex_state = await _get_state(session, user.id, exercise_id)
        suggested = None
        working = None
        if ex_state:
            suggested = ex_state.suggested_weight or ex_state.working_weight
            working = ex_state.working_weight
            # Scrub legacy sticky notes — notes are session-scoped via ExerciseNoteLog
            if ex_state.note:
                ex_state.note = None
                await session.commit()
        data_now = await state.get_data()
        next_set = 1
        now_line = ""
        has_slot_sets = False
        logged_prior: list[dict] = []
        sid = data_now.get("session_id")
        note = await _session_exercise_note(
            session,
            user_id=user.id,
            exercise_id=exercise_id,
            session_id=sid,
        )
        if sid:
            result = await session.execute(
                select(WorkoutSession)
                .where(WorkoutSession.id == sid)
                .options(selectinload(WorkoutSession.sets))
            )
            ws = result.scalar_one_or_none()
            if ws:
                repl = get_session_replacements(ws).get(str(exercise_id))
                if repl and repl.get("name"):
                    await callback.answer(
                        f"Уже заменено на {repl['name']}",
                        show_alert=True,
                    )
                    return
                prior_rows = _sets_for_exercise(
                    ws, exercise_id=exercise_id, exercise_name=exercise.name
                )
                logged_prior = _logged_parts_from_sets(prior_rows)
                if logged_prior:
                    next_set = _next_set_from_parts(logged_prior)
                    has_slot_sets = True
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

    opening = {
        "exercise_id": exercise_id,
        "free_exercise": None,
        "replace_slot_id": None,
        "replace_slot_name": None,
        "replace_archive_id": None,
        "replace_source_id": None,
        "replace_source_name": None,
        "draft_reps": None,
        "logged": logged_prior,
        "current_set": next_set,
        "drop_index": 0,
        "last_action_at": touch_action_iso(),
        "machine_name": machine_name,
        "live_suggest": None,
    }
    if not logged_prior:
        window = _apply_set_window(
            data_now,
            count_rest=True,
            anchor_finish=not bool(getattr(exercise, "timed", False)),
        )
        window.pop("logged", None)
        opening.update(window)
    await state.update_data(**opening)
    if not logged_prior:
        await _remember_next_set_started(
            data_now.get("session_id"), opening.get("set_started_at")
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
    data = await state.get_data()
    show_repl = _can_show_replace(data, has_slot_sets=has_slot_sets)

    # Resume mid-exercise: restore after_set screen with saved sets
    if logged_prior:
        await _show_after_set(callback.message, state, edit=True)
        await callback.answer(toast or f"Продолжаем с подхода {next_set}")
        return

    extra = now_line
    pr_line = format_pr_line(pr)
    if pr_line:
        extra += f"\n{ui.label_pr(pr_line)}"
    if note:
        extra += f"\n{ui.ICO_NOTE} Заметка: {note}"
    if plan_html:
        extra += f"\n\n{plan_html}"

    async with SessionLocal() as session:
        exercise = await session.get(TemplateExercise, exercise_id)
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        ex_state = await _get_state(session, user.id, exercise_id)
        last_reps = ex_state.last_reps if ex_state else None
        last_diff = ex_state.last_difficulty if ex_state else None
        if is_timed(exercise):
            header = (
                f"{_ex_title(exercise.name, data, exercise)}\n"
                f"{ui.label_target(_target_label(exercise))}{loaded['hint']}{extra}"
            )
            await _open_timed_hold(
                callback.message,
                state,
                exercise=exercise,
                tg_user_id=callback.from_user.id,
                edit=True,
                header=header,
                last_sec=last_reps,
                difficulty=last_diff,
                show_replace=show_repl,
            )
            await callback.answer(toast)
            return
        if is_bodyweight(exercise):
            await state.update_data(draft_weight=0.0)
            await state.set_state(WorkoutSG.reps)
            data = await state.get_data()
            kb = await _reps_kb_from_data(
                exercise, data, last_reps, show_replace=show_repl
            )
        else:
            await state.set_state(WorkoutSG.weight)
            data = await state.get_data()
            kb = await _weight_kb_from_data(
                exercise, ex_state, data, show_replace=show_repl
            )

    if is_bodyweight(exercise):
        await callback.message.edit_text(
            f"{_ex_title(exercise.name, data, exercise)}\n{ui.label_target(target)}"
            f"{loaded['hint']}{extra}{rest_line(data)}\n\n{_bw_load_line(data)}\n"
            "Сколько повторений? (или напиши число)",
            reply_markup=kb,
        )
    else:
        await callback.message.edit_text(
            f"{_ex_title(exercise.name, data, exercise)}\n{ui.label_target(target)}"
            f"{loaded['hint']}{extra}{rest_line(data)}\n\n{_set_prompt(data)}\n"
            "Выбери вес или напиши число:",
            reply_markup=kb,
        )
    await callback.answer(toast)


def _pool_scope(raw: str | None) -> str:
    key = (raw or "archive").strip().lower()
    if key in {"m", "mine", "my", "moi"}:
        return "mine"
    return "archive"


async def _open_replace_list(
    callback: CallbackQuery,
    state: FSMContext,
    *,
    page: int = 0,
    scope: str = "archive",
) -> None:
    if callback.message is None or callback.from_user is None:
        return
    data = await state.get_data()
    mode = _card_mode(data)
    scope_key = _pool_scope(scope)
    # Free session map → treat pool as arch create/add flow
    if data.get("free_session") and mode not in {"add_today", "add_prog", "repl"}:
        await state.update_data(card_mode="arch")
        mode = "arch"
        data = await state.get_data()
    async with SessionLocal() as session:
        from app.services.crew import fix_active_crew

        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        await fix_active_crew(session, user)
        template_exercises = []
        tid = data.get("template_id")
        if tid:
            tpl = await load_template_with_exercises(session, int(tid))
            if tpl:
                template_exercises = list(tpl.exercises)

        pool_items = await list_pool(
            session,
            viewer_user_id=user.id,
            crew_id=user.active_crew_id,
            scope=scope_key,
        )
        scope_label = "Мои упражнения" if scope_key == "mine" else "Архив"

        if _is_free_card_mode(mode):
            from app.services.exercise_replace import ReplaceCandidate, muscle_diff
            from app.data.muscle_groups import parse_muscle_groups

            exclude = {name_key(ex.name) for ex in template_exercises}
            candidates = []
            for item in pool_items:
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
            if mode == "add_prog":
                title = (
                    f"📌 {ui.b('Добавить в программу')}\n"
                    f"<i>{ui.esc(scope_label)} · навсегда в шаблон</i>"
                )
            elif mode == "arch":
                title = (
                    f"🧰 {ui.b(scope_label)}\n"
                    f"<i>выбери карточку · сразу в лог</i>"
                )
            else:
                title = (
                    f"➕ {ui.b('Добавить на сегодня')}\n"
                    f"<i>{ui.esc(scope_label)} · только эта тренировка</i>"
                )
        else:
            exercise_id = data.get("exercise_id") or data.get("replace_source_id")
            if not exercise_id:
                await callback.answer("Нет упражнения для замены", show_alert=True)
                return
            if data.get("logged"):
                await callback.answer("Сначала отмени записанные подходы", show_alert=True)
                return
            source = await session.get(TemplateExercise, int(exercise_id))
            if not source:
                await callback.answer("Упражнение удалено", show_alert=True)
                return
            candidates = await list_replace_candidates(
                session,
                source=source,
                template_exercises=template_exercises,
                viewer_user_id=user.id,
                crew_id=user.active_crew_id,
            )
            # Keep ranking, but filter to the chosen scope
            pool_ids = {item.id for item in pool_items}
            pool_keys = {item.name_key for item in pool_items}
            candidates = [
                c
                for c in candidates
                if c.archive.id in pool_ids or c.archive.name_key in pool_keys
            ]
            await state.update_data(
                replace_source_id=int(exercise_id),
                replace_source_name=source.name,
            )
            title = (
                f"🔄 {ui.b('Замена на эту тренировку')}\n"
                f"<i>вместо {ui.esc(source.name)} · {ui.esc(scope_label)}</i>\n\n"
                "Сверху — лучшее совпадение по мышцам:"
            )

    await state.update_data(pool_scope=scope_key)
    await state.set_state(WorkoutSG.pick_replace)
    await callback.message.edit_text(
        title,
        reply_markup=workout_replace_kb(
            candidates, page=page, mode=mode, scope=scope_key
        ),
    )
    await callback.answer()

async def _replace_source(
    callback: CallbackQuery, state: FSMContext
) -> tuple[int, str] | None:
    """Validated (source_exercise_id, source_name) for the slot being replaced."""
    data = await state.get_data()
    exercise_id = data.get("exercise_id") or data.get("replace_source_id")
    if not exercise_id:
        await callback.answer("Нет упражнения для замены", show_alert=True)
        return None
    if data.get("logged"):
        await callback.answer("Сначала отмени записанные подходы", show_alert=True)
        return None
    async with SessionLocal() as session:
        source = await session.get(TemplateExercise, int(exercise_id))
        if not source:
            await callback.answer("Упражнение удалено", show_alert=True)
            return None
        source_name = source.name
    await state.update_data(
        replace_source_id=int(exercise_id), replace_source_name=source_name
    )
    return int(exercise_id), source_name


@router.callback_query(F.data == "wo:repl")
async def replace_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    src = await _replace_source(callback, state)
    if src is None:
        return
    await state.update_data(card_mode="repl")
    await state.set_state(WorkoutSG.pick_replace)
    await safe_edit_text(
        callback.message,
        f"🔄 {ui.b('Замена на эту тренировку')}\n"
        f"<i>вместо {ui.esc(src[1])}</i>\n\n"
        "Найди через поиск, возьми из «Мои»/архива, сфоткай или заведи новое.\n"
        f"<i>Новое попадёт в «Мои упражнения», в программе слот "
        f"меняется только сегодня.</i>",
        reply_markup=workout_replace_menu_kb(mode="repl"),
    )
    await callback.answer()


@router.callback_query(F.data == "wo:addtoday")
async def add_today_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    data = await state.get_data()
    if not data.get("session_id"):
        await callback.answer("Сначала начни тренировку", show_alert=True)
        return
    await state.update_data(
        card_mode="add_today",
        replace_source_id=None,
        replace_source_name=None,
        replace_slot_id=None,
        replace_slot_name=None,
        replace_archive_id=None,
    )
    await state.set_state(WorkoutSG.pick_replace)
    await safe_edit_text(
        callback.message,
        f"➕ {ui.b('Добавить на сегодня')}\n\n"
        "Найди через поиск, возьми из «Мои»/архива, сфоткай или заведи новое.\n"
        f"<i>Только эта тренировка · карточка останется в «Мои упражнения».</i>",
        reply_markup=workout_replace_menu_kb(mode="add_today"),
    )
    await callback.answer()


async def _program_template_for_actor(
    callback: CallbackQuery, data: dict
) -> WorkoutTemplate | None:
    """Session template the caller may edit permanently, else alert + None."""
    from app.services.crew import fix_active_crew

    tid = data.get("template_id")
    if not data.get("session_id") or not tid:
        await callback.answer("Нужна тренировка по шаблону", show_alert=True)
        return None
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        await fix_active_crew(session, user)
        template = await session.get(WorkoutTemplate, int(tid))
        if template is None:
            await callback.answer("Шаблон удалён", show_alert=True)
            return None
        if not _can_add_to_template(user, template):
            await callback.answer("Только админ своей тусовки", show_alert=True)
            return None
        return template


@router.callback_query(F.data == "wo:addprog")
async def add_program_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None:
        return
    data = await state.get_data()
    template = await _program_template_for_actor(callback, data)
    if template is None:
        return
    await state.update_data(
        card_mode="add_prog",
        replace_source_id=None,
        replace_source_name=None,
        replace_slot_id=None,
        replace_slot_name=None,
        replace_archive_id=None,
    )
    await state.set_state(WorkoutSG.pick_replace)
    await safe_edit_text(
        callback.message,
        f"📌 {ui.b('Добавить в программу')}\n"
        f"<i>шаблон «{ui.esc(template.name)}» · навсегда, для всей тусовки</i>\n\n"
        "Найди через поиск, возьми из «Мои»/архива, сфоткай или заведи новое.",
        reply_markup=workout_replace_menu_kb(mode="add_prog"),
    )
    await callback.answer()


@router.callback_query(F.data == "wo:archmenu")
async def arch_menu_start(callback: CallbackQuery, state: FSMContext) -> None:
    """First screen of «Мои упражнения» create flow (not the pool list)."""
    if callback.message is None:
        return
    await state.update_data(
        card_mode="arch",
        replace_source_id=None,
        replace_source_name=None,
        replace_slot_id=None,
        replace_slot_name=None,
        replace_archive_id=None,
    )
    await state.set_state(WorkoutSG.pick_replace)
    await safe_edit_text(
        callback.message,
        f"🧰 {ui.b('Мои упражнения')}\n\n"
        "Найди через поиск, возьми из «Мои»/архива, сфоткай или заведи новое.\n"
        f"<i>Карточка сохранится · сразу можно логировать.</i>",
        reply_markup=workout_replace_menu_kb(mode="arch"),
    )
    await callback.answer()

@router.callback_query(F.data == "wo:repllist")
@router.callback_query(F.data.startswith("wo:repllist:"))
async def replace_list(callback: CallbackQuery, state: FSMContext) -> None:
    scope = "archive"
    if callback.data and callback.data.startswith("wo:repllist:"):
        scope = _pool_scope(callback.data.split(":")[-1])
    await _open_replace_list(callback, state, page=0, scope=scope)


@router.callback_query(WorkoutSG.pick_replace, F.data.startswith("wo:replp:"))
async def replace_page(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None:
        return
    parts = callback.data.split(":")
    # wo:replp:{scope}:{page} or legacy wo:replp:{page}
    if len(parts) >= 4:
        scope = _pool_scope(parts[-2])
        page = int(parts[-1])
    else:
        data = await state.get_data()
        scope = _pool_scope(data.get("pool_scope"))
        page = int(parts[-1])
    await _open_replace_list(callback, state, page=page, scope=scope)


@router.callback_query(F.data.startswith("wo:replpick:"))
@router.callback_query(F.data.startswith("wo:addpick:"))
async def replace_pick(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.data is None or callback.from_user is None:
        return
    arch_id = int(callback.data.split(":")[-1])
    data = await state.get_data()
    mode = _card_mode(data)
    if _is_free_card_mode(mode):
        await _apply_replacement(callback, state, arch_id)
        return
    source_id = data.get("replace_source_id") or data.get("exercise_id")
    if not source_id:
        await callback.answer("Нет исходного упражнения", show_alert=True)
        return
    async with SessionLocal() as session:
        from app.services.crew import fix_active_crew

        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        await fix_active_crew(session, user)
        source = await session.get(TemplateExercise, int(source_id))
        item = await session.get(ExerciseArchive, arch_id)
        if not source or not item:
            await callback.answer("Не найдено", show_alert=True)
            return
        template_exercises = []
        tid = data.get("template_id")
        if tid:
            tpl = await load_template_with_exercises(session, int(tid))
            if tpl:
                template_exercises = list(tpl.exercises)
        candidates = await list_replace_candidates(
            session,
            source=source,
            template_exercises=template_exercises,
            viewer_user_id=user.id,
            crew_id=user.active_crew_id,
        )
        cand = next((c for c in candidates if c.archive.id == arch_id), None)
        if cand is None:
            cand = build_candidate(source, item, viewer_user_id=user.id)
        text = preview_text(source_name=source.name, candidate=cand)
    await state.set_state(WorkoutSG.confirm_replace)
    await callback.message.edit_text(
        text,
        reply_markup=workout_replace_confirm_kb(arch_id),
    )
    await callback.answer()


@router.callback_query(WorkoutSG.confirm_replace, F.data.startswith("wo:replok:"))
async def replace_confirm(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None or callback.data is None:
        return
    await _apply_replacement(callback, state, int(callback.data.split(":")[-1]))


async def _add_archive_to_program(
    callback: CallbackQuery, state: FSMContext, arch_id: int
) -> None:
    """Append archive item to the session template for good, then open its card."""
    from app.services.archive import add_exercise_to_template
    from app.services.program_changelog import log_program_change

    data = await state.get_data()
    template = await _program_template_for_actor(callback, data)
    if template is None:
        return
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        item = await session.get(ExerciseArchive, arch_id)
        if not item:
            await callback.answer("Нет в архиве", show_alert=True)
            return
        added, msg = await add_exercise_to_template(
            session,
            template.id,
            name=item.name,
            target_sets=item.target_sets,
            target_reps_min=item.target_reps_min,
            target_reps_max=item.target_reps_max,
            weight_step=item.weight_step,
            machine_name=item.machine_name,
            muscle_groups=item.muscle_groups,
            superset_pair_key=item.superset_pair_key,
            bodyweight=bool(item.bodyweight),
            timed=bool(getattr(item, "timed", False)),
            archive_owner_id=item.owner_user_id,
        )
        if added is None:
            await callback.answer(msg, show_alert=True)
            return
        await session.flush()
        await log_program_change(
            session,
            action="ex.add",
            actor_user_id=user.id,
            exercise_name=added.name,
            template_name=template.name,
            exercise_id=added.id,
            template_id=template.id,
            detail=(
                f"{added.target_sets}×{added.target_reps_min}-{added.target_reps_max}"
                f" шаг {added.weight_step:g} (из тренировки)"
            ),
            crew_id=template.crew_id,
        )
        await session.commit()
        new_id = added.id
    await state.update_data(
        card_mode=None,
        repl_draft=None,
        repl_match_list=None,
        repl_had_matches=False,
        repl_return_matches=False,
    )
    await _open_template_exercise_card(
        callback, state, new_id, toast="📌 Добавлено в программу"
    )


async def _apply_replacement(
    callback: CallbackQuery, state: FSMContext, arch_id: int
) -> None:
    """Open archive item as today's free card; if replace-mode, also bind to a slot."""
    if callback.message is None or callback.from_user is None:
        return
    data = await state.get_data()
    mode = _card_mode(data)
    if mode == "add_prog":
        await _add_archive_to_program(callback, state, arch_id)
        return
    source_id = data.get("replace_source_id") or data.get("exercise_id")
    source_name = data.get("replace_source_name") or "упражнение"
    if not _is_free_card_mode(mode) and not source_id:
        await callback.answer("Нет исходного упражнения", show_alert=True)
        return
    async with SessionLocal() as session:
        item = await session.get(ExerciseArchive, arch_id)
        if not item:
            await callback.answer("Нет в архиве", show_alert=True)
            return
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        free = {
            "name": item.name,
            "target_sets": item.target_sets,
            "target_reps_min": item.target_reps_min,
            "target_reps_max": item.target_reps_max,
            "weight_step": item.weight_step,
            "machine_name": None,
            "bodyweight": bool(getattr(item, "bodyweight", False)) and not bool(getattr(item, "timed", False)),
            "timed": bool(getattr(item, "timed", False)),
        }
        machine_name = await _resolve_machine(
            session, name=item.name, exercise=item
        )
        free["machine_name"] = machine_name
        user_id = user.id
        exercise_name = item.name

    patch = {
        "exercise_id": None,
        "free_exercise": free,
        "replace_archive_id": arch_id,
        "repl_field": None,
        "draft_reps": None,
        "draft_weight": None,
        "logged": [],
        "current_set": 1,
        "drop_index": 0,
        "last_action_at": touch_action_iso(),
        "machine_name": machine_name,
        "live_suggest": None,
        "week_plan": None,
        "week_plan_html": None,
        "ai_plan_kg": None,
        "ai_plan_reps": None,
        "ai_plan_rpe": None,
    }
    window = _apply_set_window(
        data,
        count_rest=True,
        anchor_finish=not free["timed"],
    )
    window.pop("logged", None)
    patch.update(window)
    # Keep draft + match list so Back from weight/reps returns to «Найдено».
    if not (data.get("repl_had_matches") and data.get("repl_match_list")):
        patch["repl_draft"] = None
    else:
        patch["repl_return_matches"] = True
    if _is_free_card_mode(mode):
        patch.update(
            replace_slot_id=None,
            replace_slot_name=None,
            replace_source_id=None,
            replace_source_name=None,
        )
        ok_msg = "В «Мои» · начинаем" if mode == "arch" else "Добавлено на сегодня"
    else:
        patch.update(
            replace_slot_id=int(source_id),
            replace_slot_name=source_name,
        )
        ok_msg = "Заменено на эту тренировку"
    await state.update_data(**patch)
    await _remember_next_set_started(data.get("session_id"), patch.get("set_started_at"))
    loaded = await _load_presets_into_state(
        state,
        user_id=user_id,
        exercise_id=None,
        exercise_name=exercise_name,
        suggested=None,
        working=None,
        set_number=1,
        drop_index=0,
    )
    data = await state.get_data()
    async with SessionLocal() as session:
        exercise = await resolve_exercise(session, data)
        if is_timed(exercise):
            header = (
                f"{_ex_title(exercise_name, data)}\n{ui.label_target(_target_label(exercise))}"
                f"{loaded['hint']}"
            )
            await _open_timed_hold(
                callback.message,
                state,
                exercise=exercise,
                tg_user_id=callback.from_user.id,
                edit=True,
                header=header,
            )
            await callback.answer(ok_msg)
            return
        if is_bodyweight(exercise):
            await state.update_data(draft_weight=0.0)
            await state.set_state(WorkoutSG.reps)
            data = await state.get_data()
            kb = await _reps_kb_from_data(exercise, data, None, show_replace=False)
            target = f"{free['target_sets']}×{free['target_reps_min']}-{free['target_reps_max']}"
            await callback.message.edit_text(
                f"{_ex_title(exercise_name, data)}\n{ui.label_target(target)}{loaded['hint']}"
                f"{rest_line(data)}\n\n{_bw_load_line(data)}\n"
                "Сколько повторений? (или напиши число)",
                reply_markup=kb,
            )
            await callback.answer(ok_msg)
            return
        kb = await _weight_kb_from_data(exercise, None, data, show_replace=False)
    await state.set_state(WorkoutSG.weight)
    target = f"{free['target_sets']}×{free['target_reps_min']}-{free['target_reps_max']}"
    await callback.message.edit_text(
        f"{_ex_title(exercise_name, data)}\n{ui.label_target(target)}{loaded['hint']}"
        f"{rest_line(data)}\n\n{_set_prompt(data)}\nВыбери вес или напиши число:",
        reply_markup=kb,
    )
    await callback.answer(ok_msg)

@router.callback_query(F.data == "wo:replback")
async def replace_back(callback: CallbackQuery, state: FSMContext) -> None:
    """Return to the original exercise card without applying a replacement."""
    if callback.message is None or callback.from_user is None:
        return
    data = await state.get_data()
    source_id = data.get("replace_source_id") or data.get("exercise_id")
    if not source_id:
        await callback.answer("Нет упражнения", show_alert=True)
        return
    await _open_template_exercise_card(callback, state, int(source_id))


def _repl_draft(data: dict):
    from app.services.machine_card import MachineCardDraft

    return MachineCardDraft.from_fsm(data.get("repl_draft"))


def _card_mode(data: dict) -> str:
    mode = data.get("card_mode") or "repl"
    if mode in {"add_today", "add_prog", "arch", "repl"}:
        return str(mode)
    return "repl"


def _is_free_card_mode(mode: str) -> bool:
    """Modes that don't replace a template slot."""
    return mode in {"add_today", "add_prog", "arch"}


def _repl_draft_text(
    source_name: str,
    draft,
    *,
    mode: str = "repl",
    foot_override: str | None = None,
) -> str:
    from app.data.muscle_groups import format_muscles_ru

    if getattr(draft, "timed", False):
        load = "на время"
    elif draft.bodyweight:
        load = "свой вес"
    else:
        load = "внешний вес"
    muscles = format_muscles_ru(draft.muscle_groups) or "—"
    machine = (draft.machine_name or "").strip() or "—"
    target = (
        f"{draft.target_sets}×{draft.target_reps_min}-{draft.target_reps_max}"
        f" · шаг {draft.weight_step:g} кг"
    )
    body = (
        f"{ui.b(draft.name)}\n"
        f"<code>{ui.esc(machine)}</code>\n"
        f"💪 {ui.esc(muscles)}\n"
        f"⚖️ {ui.esc(load)} · {ui.ICO_TARGET} {ui.b(target)}"
    )
    if draft.confidence is not None:
        body += f"\n<i>ИИ {draft.confidence:.0%}</i>"
    if not draft.muscle_groups:
        body += "\n⚠ мышцы не указаны — нажми «Мышцы»"
    if mode == "arch":
        head = f"📷 {ui.b('Новое в «Мои упражнения»')}"
        mid = ""
        foot = "Сохраним карточку и сразу начнём лог."
    elif mode == "add_today":
        head = f"➕ {ui.b('Добавить на сегодня')}"
        foot = (
            f"🧰 Карточка сохранится в {ui.b('Мои упражнения')} — "
            f"в программе навсегда ничего не меняется, только сегодня."
        )
        mid = ""
    elif mode == "add_prog":
        head = f"📌 {ui.b('Добавить в программу')}"
        foot = "Упражнение навсегда встанет в конец этого шаблона."
        mid = ""
    else:
        head = f"🔄 {ui.b('Замена на эту тренировку')}"
        mid = f"\n<i>вместо {ui.esc(source_name)}</i>"
        foot = (
            f"🧰 Карточка сохранится в {ui.b('Мои упражнения')} — "
            f"в программе навсегда ничего не меняется, только сегодня."
        )
    if foot_override is not None:
        foot = foot_override
    return f"{head}{mid}\n\n{ui.card(body)}\n\n{foot}"


async def _repl_matches(
    callback_or_message,
    *,
    name: str,
    machine_name: str | None,
    muscles: list[str] | None = None,
) -> list[tuple[int, str]]:
    """Soft-match visible archive + recent sightings (same movement, even other rack)."""
    from app.services.crew import fix_active_crew
    from app.services.machine_card import find_card_duplicates

    tg_user = callback_or_message.from_user
    async with SessionLocal() as session:
        user = await get_or_create_user(session, tg_user.id, tg_user.full_name or "Athlete")
        await fix_active_crew(session, user)
        dups = await find_card_duplicates(
            session,
            name=name,
            machine_name=machine_name,
            viewer_user_id=user.id,
            crew_id=user.active_crew_id,
            muscles=muscles,
        )
        return dups.take_existing_candidates()


async def _show_repl_draft(target, state: FSMContext, *, edit: bool) -> None:
    data = await state.get_data()
    draft = _repl_draft(data)
    if draft is None:
        return
    mode = _card_mode(data)
    await state.set_state(WorkoutSG.replace_draft)
    text = _repl_draft_text(
        data.get("replace_source_name") or "упражнение", draft, mode=mode
    )
    kb = workout_replace_draft_kb(
        bodyweight=draft.bodyweight,
        timed=bool(getattr(draft, "timed", False)),
        mode=mode,
    )
    if edit:
        await safe_edit_text(target, text, reply_markup=kb)
    else:
        await target.answer(text, reply_markup=kb)


async def _offer_matches_or_draft(target, state: FSMContext, *, edit: bool, who) -> None:
    """If the same movement already exists, offer it before creating a new card."""
    data = await state.get_data()
    draft = _repl_draft(data)
    if draft is None:
        return
    mode = _card_mode(data)
    matches = await _repl_matches(
        who,
        name=draft.name,
        machine_name=draft.machine_name,
        muscles=draft.muscle_groups,
    )
    if not matches:
        await state.update_data(repl_had_matches=False, repl_match_list=None)
        await _show_repl_draft(target, state, edit=edit)
        return
    await state.set_state(WorkoutSG.replace_draft)
    await state.update_data(
        repl_had_matches=True,
        repl_match_list=[[int(i), str(lab)] for i, lab in matches],
    )
    await _render_matches_screen(target, state, matches=matches, edit=edit)


async def _render_matches_screen(
    target,
    state: FSMContext,
    *,
    matches: list[tuple[int, str]],
    edit: bool,
) -> None:
    data = await state.get_data()
    draft = _repl_draft(data)
    if draft is None:
        return
    mode = _card_mode(data)
    await state.set_state(WorkoutSG.replace_draft)
    text = (
        _repl_draft_text(
            data.get("replace_source_name") or "упражнение",
            draft,
            mode=mode,
            foot_override="✅ <b>Найдено!</b> Вот:",
        )
    )
    kb = workout_replace_matches_kb(matches, has_draft=True, mode=mode)
    if edit:
        await safe_edit_text(target, text, reply_markup=kb)
    else:
        await target.answer(text, reply_markup=kb)


@router.callback_query(F.data == "wo:replphoto")
@router.callback_query(F.data == "wo:archphoto")
async def replace_photo_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    data = await state.get_data()
    if callback.data == "wo:archphoto":
        await state.update_data(card_mode="arch")
        mode = "arch"
    else:
        mode = _card_mode(data)
    if mode == "arch":
        hint = "<i>в «Мои упражнения» и сразу в лог</i>"
        # From free-session map with logged sets → back to that card
        if data.get("free_session") and data.get("session_id"):
            back = "wo:freemap"
        else:
            back = "wo:archmenu"
    elif mode == "add_today":
        hint = "<i>только на сегодня</i>"
        back = "wo:addtoday"
    elif mode == "add_prog":
        hint = "<i>в программу навсегда</i>"
        back = "wo:addprog"
    else:
        src = await _replace_source(callback, state)
        if src is None:
            return
        hint = f"<i>вместо {ui.esc(src[1])} · только на сегодня</i>"
        back = "wo:repl"
    await state.set_state(WorkoutSG.replace_photo_wait)
    await safe_edit_text(
        callback.message,
        f"📷 Пришли <b>фото тренажёра</b>\n{hint}",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=ui.BTN_BACK, callback_data=back)]]
        ),
    )
    await callback.answer()


@router.message(WorkoutSG.pick_archive, F.photo)
async def arch_photo_direct(message: Message, state: FSMContext) -> None:
    """Fast path: user sends a photo while the pool is open."""
    if message.from_user is None or not message.photo:
        return
    await state.update_data(card_mode="arch")
    await state.set_state(WorkoutSG.replace_photo_wait)
    await _recognize_replace_photo(message, state)


@router.message(WorkoutSG.replace_photo_wait, F.photo)
async def replace_photo_receive(message: Message, state: FSMContext) -> None:
    if message.from_user is None or not message.photo:
        return
    await _recognize_replace_photo(message, state)


async def _recognize_replace_photo(message: Message, state: FSMContext) -> None:
    from io import BytesIO

    from app.services.archive import list_archive_visible
    from app.services.crew import fix_active_crew
    from app.services.machine_card import (
        pick_ai_photo,
        recognize_machine_photo,
        register_sighting,
    )

    buf = BytesIO()
    await message.bot.download(pick_ai_photo(message.photo), destination=buf)
    image_bytes = buf.getvalue()
    if not image_bytes:
        await message.answer("Не удалось скачать фото. Пришли ещё раз.")
        return

    data = await state.get_data()
    mode = _card_mode(data)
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
        known = [{"name": a.name, "machine_name": a.machine_name} for a in visible[:40]]
        uid, ulabel, crew_id = user.id, user.display_name, user.active_crew_id

    wait = await message.answer("Смотрю фото…")
    draft, err = await recognize_machine_photo(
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
    if err or not draft:
        await message.answer(
            (err or "Не разобрал фото.")
            + " Пришли другое фото или выбери из списка.",
            reply_markup=workout_replace_menu_kb(mode=mode),
        )
        await state.set_state(WorkoutSG.pick_replace)
        return
    async with SessionLocal() as session:
        await register_sighting(
            session, draft=draft, user_id=uid, crew_id=crew_id
        )
        await session.commit()
    await state.update_data(repl_draft=draft.to_fsm(), card_mode=mode)
    await _offer_matches_or_draft(message, state, edit=False, who=message)


@router.message(WorkoutSG.replace_photo_wait)
async def replace_photo_need_photo(message: Message) -> None:
    await message.answer("Нужно именно фото тренажёра. Или «Назад» в сообщении выше.")


@router.callback_query(F.data == "wo:replnew")
async def replace_new(callback: CallbackQuery, state: FSMContext) -> None:
    """Own exercise from scratch: ask for the name first."""
    if callback.message is None:
        return
    data = await state.get_data()
    mode = _card_mode(data)
    seed = {
        "name": "?",
        "machine_name": None,
        "muscle_groups": [],
        "bodyweight": False,
        "target_sets": 3,
        "target_reps_min": 8,
        "target_reps_max": 12,
        "weight_step": 2.5,
    }
    # Back → matches if we came from duplicates screen; else mode menu.
    back = "wo:rd:matches"
    if not _is_free_card_mode(mode):
        src = await _replace_source(callback, state)
        if src is None:
            return
        async with SessionLocal() as session:
            source = await session.get(TemplateExercise, src[0])
            from app.data.muscle_groups import parse_muscle_groups

            if source:
                seed = {
                    "name": "?",
                    "machine_name": None,
                    "muscle_groups": parse_muscle_groups(source.muscle_groups),
                    "bodyweight": bool(source.bodyweight) and not bool(getattr(source, "timed", False)),
                    "timed": bool(getattr(source, "timed", False)),
                    "target_sets": source.target_sets,
                    "target_reps_min": source.target_reps_min,
                    "target_reps_max": source.target_reps_max,
                    "weight_step": source.weight_step,
                }
        mid = f"<i>вместо {ui.esc(src[1])} · только на сегодня</i>"
    elif mode == "arch":
        mid = "<i>в «Мои упражнения» и сразу в лог</i>"
    elif mode == "add_prog":
        mid = "<i>в программу навсегда</i>"
    else:
        mid = "<i>только на сегодня</i>"
    await state.update_data(repl_draft=seed, repl_field="name", card_mode=mode)
    await state.set_state(WorkoutSG.replace_edit_field)
    await safe_edit_text(
        callback.message,
        f"➕ {ui.b('Новое упражнение')}\n{mid}\n\n"
        "Напиши название — потом поправишь тренажёр/мышцы/цель.\n"
        f"Карточка останется в {ui.b('Мои упражнения')}.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=ui.BTN_BACK, callback_data=back)]]
        ),
    )
    await callback.answer()


@router.callback_query(F.data == "wo:rd:save")
async def replace_draft_save(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None:
        return
    from app.services.archive import upsert_archive_for_actor
    from app.services.crew import fix_active_crew
    from app.services.machine_card import bind_sighting_archive, resolve_existing_on_save

    data = await state.get_data()
    draft = _repl_draft(data)
    if draft is None or draft.name == "?":
        await callback.answer("Сначала задай название", show_alert=True)
        return
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        await fix_active_crew(session, user)
        existing_id = await resolve_existing_on_save(
            session,
            draft=draft,
            viewer_user_id=user.id,
            crew_id=user.active_crew_id,
        )
        if existing_id is not None:
            arch_id = existing_id
            await bind_sighting_archive(
                session,
                user_id=user.id,
                name=draft.name,
                archive_id=arch_id,
                crew_id=user.active_crew_id,
            )
        else:
            item = await upsert_archive_for_actor(
                session,
                draft.name,
                actor_user_id=user.id,
                is_superadmin=bool(user.is_admin),
                target_sets=draft.target_sets,
                target_reps_min=draft.target_reps_min,
                target_reps_max=draft.target_reps_max,
                weight_step=draft.weight_step,
                machine_name=draft.machine_name,
                muscle_groups=draft.muscle_groups_json(),
                bodyweight=draft.bodyweight,
                timed=bool(getattr(draft, "timed", False)),
                overwrite_targets=True,
                overwrite_machine=True,
                overwrite_muscle_groups=True,
                overwrite_bodyweight=True,
                overwrite_timed=True,
            )
            await session.flush()
            arch_id = item.id
            await bind_sighting_archive(
                session,
                user_id=user.id,
                name=draft.name,
                archive_id=arch_id,
                crew_id=user.active_crew_id,
            )
        await session.commit()
    await _apply_replacement(callback, state, arch_id)


@router.callback_query(F.data == "wo:rd:show")
async def replace_draft_show(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    if _repl_draft(await state.get_data()) is None:
        await callback.answer("Черновик потерян, начни замену заново", show_alert=True)
        return
    await _show_repl_draft(callback.message, state, edit=True)
    await callback.answer()


def _matches_from_stored(data: dict) -> list[tuple[int, str]]:
    matches: list[tuple[int, str]] = []
    for row in data.get("repl_match_list") or []:
        try:
            matches.append((int(row[0]), str(row[1])))
        except (TypeError, ValueError, IndexError):
            continue
    return matches


async def _try_back_to_matches(
    callback: CallbackQuery, state: FSMContext, data: dict
) -> bool:
    """If user took a match («Взять…») then Back with empty log → restore «Найдено»."""
    if callback.message is None:
        return False
    if not data.get("repl_return_matches"):
        return False
    matches = _matches_from_stored(data)
    if not matches or _repl_draft(data) is None:
        return False
    await state.update_data(
        free_exercise=None,
        replace_archive_id=None,
        exercise_id=None,
        draft_reps=None,
        draft_weight=None,
        logged=[],
        current_set=1,
        drop_index=0,
        repl_return_matches=False,
        repl_had_matches=True,
        repl_match_list=[[int(i), str(lab)] for i, lab in matches],
    )
    await _render_matches_screen(
        callback.message, state, matches=matches, edit=True
    )
    await callback.answer()
    return True


@router.callback_query(F.data == "wo:rd:matches")
async def replace_back_to_matches(callback: CallbackQuery, state: FSMContext) -> None:
    """Back from draft/create → экран «Взять существующее», не меню."""
    if callback.message is None or callback.from_user is None:
        return
    data = await state.get_data()
    mode = _card_mode(data)
    matches = _matches_from_stored(data)
    if not matches and _repl_draft(data) is not None:
        draft = _repl_draft(data)
        assert draft is not None
        matches = await _repl_matches(
            callback,
            name=draft.name,
            machine_name=draft.machine_name,
            muscles=draft.muscle_groups,
        )
    if matches and _repl_draft(data) is not None:
        await state.update_data(
            repl_had_matches=True,
            repl_match_list=[[int(i), str(lab)] for i, lab in matches],
        )
        await _render_matches_screen(
            callback.message, state, matches=matches, edit=True
        )
        await callback.answer()
        return
    # Не было экрана дублей — меню режима
    if mode == "arch":
        await arch_menu_start(callback, state)
        return
    if mode == "add_today":
        await add_today_start(callback, state)
        return
    if mode == "add_prog":
        await add_program_start(callback, state)
        return
    await replace_start(callback, state)


_REPL_FIELD_PROMPTS = {
    "name": "Новое название:",
    "mach": "Тренажёр (бренд/тип), или «-» чтобы очистить:",
    "tgt": "Цель: подходы повторы_мин повторы_макс [шаг_кг]\nПример: 3 8 12 2.5",
}


@router.callback_query(F.data.in_({"wo:rd:name", "wo:rd:mach", "wo:rd:tgt"}))
async def replace_draft_edit_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.data is None:
        return
    if _repl_draft(await state.get_data()) is None:
        await callback.answer("Черновик потерян, начни замену заново", show_alert=True)
        return
    field = callback.data.split(":")[-1]
    await state.update_data(repl_field=field)
    await state.set_state(WorkoutSG.replace_edit_field)
    await callback.message.answer(_REPL_FIELD_PROMPTS[field])
    await callback.answer()


def _parse_repl_targets(text: str) -> tuple[int, int, int, float] | None:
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


@router.message(WorkoutSG.replace_edit_field)
async def replace_draft_edit_save(message: Message, state: FSMContext) -> None:
    raw = " ".join((message.text or "").split())
    data = await state.get_data()
    field = data.get("repl_field")
    draft = dict(data.get("repl_draft") or {})
    if not draft or field not in _REPL_FIELD_PROMPTS:
        await message.answer("Черновик потерян, начни замену заново.")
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
        parsed = _parse_repl_targets(raw)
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
        await _offer_matches_or_draft(message, state, edit=False, who=message)
    else:
        await _show_repl_draft(message, state, edit=False)


@router.callback_query(F.data == "wo:rd:bw")
async def replace_draft_toggle_bw(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    data = await state.get_data()
    draft = dict(data.get("repl_draft") or {})
    if not draft:
        await callback.answer("Черновик потерян", show_alert=True)
        return
    draft["bodyweight"] = not bool(draft.get("bodyweight"))
    if draft["bodyweight"]:
        draft["timed"] = False
    await state.update_data(repl_draft=draft)
    await _show_repl_draft(callback.message, state, edit=True)
    await callback.answer("Свой вес" if draft["bodyweight"] else "Внешний вес")


@router.callback_query(F.data == "wo:rd:time")
async def replace_draft_toggle_timed(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    data = await state.get_data()
    draft = dict(data.get("repl_draft") or {})
    if not draft:
        await callback.answer("Черновик потерян", show_alert=True)
        return
    draft["timed"] = not bool(draft.get("timed"))
    if draft["timed"]:
        draft["bodyweight"] = False
    await state.update_data(repl_draft=draft)
    await _show_repl_draft(callback.message, state, edit=True)
    await callback.answer("На время" if draft["timed"] else "Повторы")


async def _render_repl_muscles(message: Message, state: FSMContext, zone_idx: int) -> None:
    from app.data.muscle_groups import format_muscles_ru

    data = await state.get_data()
    keys = list((data.get("repl_draft") or {}).get("muscle_groups") or [])
    await safe_edit_text(
        message,
        f"💪 Мышцы: {format_muscles_ru(keys)}\n"
        "<i>Первая отмеченная = основная.</i>",
        reply_markup=muscle_groups_kb(
            selected=keys,
            zone_idx=zone_idx,
            callback_prefix="wo:rd:m",
            back_cb="wo:rd:show",
        ),
    )


@router.callback_query(F.data == "wo:rd:mus")
async def replace_draft_muscles(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    await _render_repl_muscles(callback.message, state, 0)
    await callback.answer()


@router.callback_query(F.data.startswith("wo:rd:m:"))
async def replace_draft_muscles_action(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.data is None:
        return
    from app.data.muscle_groups import MUSCLE_KEYS, MUSCLE_ZONES

    parts = callback.data.split(":")
    action = parts[3]
    if action == "done":
        await _show_repl_draft(callback.message, state, edit=True)
        await callback.answer()
        return
    data = await state.get_data()
    draft = dict(data.get("repl_draft") or {})
    if not draft:
        await callback.answer("Черновик потерян", show_alert=True)
        return
    arg = int(parts[4])
    if action == "z":
        await _render_repl_muscles(callback.message, state, arg)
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
    zone_idx = next(
        (i for i, (_, zk) in enumerate(MUSCLE_ZONES) if key in zk),
        0,
    )
    await _render_repl_muscles(callback.message, state, zone_idx)
    await callback.answer()


@router.callback_query(WorkoutSG.difficulty, F.data == "wo:note")
async def note_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    await state.set_state(WorkoutSG.note)
    await callback.message.answer(
        "Заметка только на эту тренировку и это упражнение "
        "(хват, боль, нюанс — не навсегда).\n"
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
            # Do not write UserExerciseState.note — sticky across days; log is enough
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
        if duration_of(p):
            row["sec"] = duration_of(p)
            row["kg"] = 0
            row["reps"] = 0
            row["timed"] = True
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
            "Тренер доступен на экране упражнения. Открой его через «Тренировка» — подходы сохранены.",
            show_alert=True,
        )
        return

    status = await get_nn_status()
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
    if is_timed(exercise):
        live["timed"] = True
        live["draft_weight"] = 0
    elif is_bodyweight(exercise):
        live["bodyweight"] = True
        # Keep draft at 0 so AI / FSM stay in reps-only mode
        live["draft_weight"] = 0
    # Prefer FSM blob; else load from DB so live_set sees card advice (anti-dup)
    week_plan = data.get("week_plan")
    if not week_plan and isinstance(ex_id, int):
        from app.services.week_plan import get_plan, plan_to_live_blob

        async with SessionLocal() as session:
            plan_row = await get_plan(session, user_id=user_id, exercise_id=ex_id)
            week_plan = plan_to_live_blob(plan_row)
    if week_plan:
        live["week_plan"] = week_plan
    if isinstance(exercise, TemplateExercise) and not live.get("bodyweight"):
        from app.services.working_weight import pinned_weights

        async with SessionLocal() as session:
            pw = (await pinned_weights(session, user_id, [exercise.id])).get(exercise.id)
        if pw is not None:
            live["pinned_weight"] = pw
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


@router.callback_query(WorkoutSG.weight, F.data == "wo:aslast")
async def as_last_ask(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    data = await state.get_data()
    parts = data.get("last_parts") or []
    pattern = data.get("last_pattern_text") or ""
    if not parts:
        await callback.answer("Нет прошлого лога", show_alert=True)
        return
    date_s = data.get("last_pattern_date") or ""
    await callback.message.edit_text(
        f"{ui.ICO_LAST} Повторить как {date_s or 'в прошлый раз'}?\n\n"
        f"{ui.b(pattern or format_logged_parts(parts))}\n\n"
        "Запишу все подходы сразу — останется выбрать сложность.",
        reply_markup=as_last_confirm_kb(),
    )
    await callback.answer()


@router.callback_query(WorkoutSG.weight, F.data == "wo:aslast:back")
async def as_last_back(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None:
        return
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
        name = exercise.name if exercise else "Упражнение"
        target = (
            f"{exercise.target_sets}×{exercise.target_reps_min}-{exercise.target_reps_max}"
            if exercise
            else ""
        )
    hint = ""
    if data.get("last_pattern_text"):
        hint = (
            f"\n{ui.ICO_LAST} Прошлый раз"
            f" ({data.get('last_pattern_date') or ''}): {data['last_pattern_text']}"
        )
    await callback.message.edit_text(
        f"{_ex_title(name, data)}\n{ui.label_target(target)}{hint}"
        f"{rest_line(data)}\n\n{_set_prompt(data)}\nВыбери вес или напиши число:",
        reply_markup=kb,
    )
    await callback.answer()


@router.callback_query(WorkoutSG.weight, F.data == "wo:aslast:ok")
async def as_last_ok(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None:
        return
    data = await state.get_data()
    parts = list(data.get("last_parts") or [])
    if not parts:
        await callback.answer("Нет прошлого лога", show_alert=True)
        return
    logged = [
        {
            "set_number": int(p.get("set_number") or (i + 1)),
            "drop_index": int(p.get("drop_index") or 0),
            "weight": float(p.get("weight") or 0),
            "reps": int(p.get("reps") or 0),
            "rpe": None,
        }
        for i, p in enumerate(parts)
    ]
    await state.update_data(
        logged=logged,
        current_set=_unique_set_count(logged),
        drop_index=0,
        last_action_at=touch_action_iso(),
    )
    await state.set_state(WorkoutSG.difficulty)
    await callback.message.edit_text(
        f"{ui.ICO_LAST} Как в прошлый раз:\n{format_logged_parts(logged)}\n\n"
        "Как в целом прошло упражнение?",
        reply_markup=difficulty_kb(),
    )
    await callback.answer()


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

    # Answer before DB/edit — mid-workout lag often expired the query id.
    await callback.answer(f"{draft:g} кг" if action != "=" else None)
    await state.update_data(draft_weight=draft, last_action_at=touch_action_iso())
    data = await state.get_data()

    async with SessionLocal() as session:
        exercise = await resolve_exercise(session, data)
        if exercise is None:
            await callback.message.answer(
                "Упражнение потеряно — вернись на карту тренировки и открой снова."
            )
            return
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
            return

        await callback.message.edit_reply_markup(
            reply_markup=await _weight_kb_from_data(exercise, ex_state, data, draft)
        )


async def _apply_typed_weight(message: Message, state: FSMContext, weight: float) -> None:
    await state.update_data(draft_weight=weight, last_action_at=touch_action_iso())
    data = await state.get_data()

    async with SessionLocal() as session:
        exercise = await resolve_exercise(session, data)
        if exercise is None:
            await message.answer(
                "Упражнение потеряно — вернись на карту тренировки и открой снова."
            )
            return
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
    duration_sec: int | None = None,
) -> None:
    data = await state.get_data()
    # Finish anchor: log-screen open for weight/reps, Stop/preset for a hold,
    # and the drop confirm for a drop segment. RPE comes after this, so the
    # countdown (started below, or after RPE) already includes that screen.
    drop = int(data.get("drop_index") or 0) > 0
    hold = duration_sec is not None and int(duration_sec) > 0
    if drop or (hold and not data.get("set_finished_at")):
        stamp = _finish_stamp(data, force=True)
    else:
        stamp = _finish_stamp(data, force=False)
    if stamp:
        data = {**data, **stamp}
    from app.services.rest import rest_fields_for_part

    logged = list(data.get("logged") or [])
    set_number = int(data.get("current_set") or 1)
    drop_index = int(data.get("drop_index") or 0)
    from app.services.week_plan import planned_target_from_fsm

    if duration_sec is not None and int(duration_sec) > 0:
        part: dict = {
            "set_number": set_number,
            "drop_index": drop_index,
            "weight": 0.0,
            "reps": 0,
            "duration_sec": int(duration_sec),
            "rpe": None,
        }
    else:
        part = {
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
    part.update(rest_fields_for_part(data))
    logged.append(part)
    updates: dict = {
        "logged": logged,
        "draft_reps": reps,
        "last_action_at": touch_action_iso(),
        **stamp,
    }
    # Consume one-shot live tip after it was stamped onto this set
    if planned and planned.get("plan_source") == "live":
        updates["live_suggest"] = None
    if duration_sec is not None and int(duration_sec) > 0:
        updates["draft_reps"] = int(duration_sec)
        updates["draft_weight"] = 0.0
    await state.update_data(**updates)

    log_level = LogLevel.minimal
    if from_user_id is not None:
        async with SessionLocal() as session:
            user = await get_or_create_user(session, from_user_id, from_user_name)
            log_level = _user_log_level(user)

    if log_level == LogLevel.detailed:
        await state.set_state(WorkoutSG.set_rpe)
        text = (
            f"RPE этого подхода (1–10):\n"
            f"<i>1 — почти без усилия · 10 — отказ</i>\n"
            f"{format_logged_parts(logged)}"
        )
        if edit:
            await target.edit_text(text, reply_markup=rpe_kb())
        else:
            await target.answer(text, reply_markup=rpe_kb())
        return

    await _show_after_set(
        target,
        state,
        edit=edit,
        with_rest=from_user_id is not None,
        tg_user_id=from_user_id,
    )


async def _show_after_set(
    target: Message,
    state: FSMContext,
    *,
    edit: bool = False,
    with_rest: bool = False,
    tg_user_id: int | None = None,
    rest_started_at: float | None = None,
    rest_total_override: int | None = None,
) -> None:
    data = await state.get_data()
    logged = data.get("logged") or []
    await state.set_state(WorkoutSG.after_set)
    # Persist immediately so exit/crash doesn't lose the set position
    try:
        await _persist_current_logged(state)
    except Exception:
        logger.exception("persist logged sets failed")
    async with SessionLocal() as session:
        exercise = await resolve_exercise(session, data)
        target_sets = exercise.target_sets if exercise else 3
        name = exercise.name if exercise else "Упражнение"
        grip_label, grip_cb = await _resolve_grip_switch(session, data)
        timed = is_timed(exercise)
        # Rest after the round, not between partners. The earlier exercise
        # still offers the partner button; the clock starts on the later one.
        between_partners = False
        if grip_cb and isinstance(exercise, TemplateExercise):
            from app.services.forearm_superset_migrate import find_superset_partner

            partner = await find_superset_partner(session, exercise)
            if partner and (partner.position, partner.id) > (
                exercise.position,
                exercise.id,
            ):
                between_partners = True

    pair_hint = _pair_hint(grip_label, grip_cb)
    base = (
        f"{_ex_title(name, data)}\n{format_logged_parts(logged)}"
        f"{pair_hint}"
    )
    from app.services.live_timers import DEFAULT_REST_SEC, remaining_seconds
    from app.services.rest import countdown_remaining, countdown_started_unix

    if rest_total_override is not None:
        rest_total = int(rest_total_override)
    else:
        rest_total = int(data.get("rest_seconds") or 0)
        if with_rest and tg_user_id and rest_total <= 0 and data.get("rest_seconds") is None:
            rest_total = DEFAULT_REST_SEC
    show_rest = bool(with_rest and tg_user_id and rest_total > 0 and not between_partners)
    shown = rest_total
    anchor = rest_started_at
    rest_already_spent = False
    if show_rest:
        if anchor is None:
            anchor = countdown_started_unix(data.get("set_finished_at"))
            if anchor is None:
                import time

                anchor = time.time()
                shown = rest_total
            else:
                shown = countdown_remaining(data.get("set_finished_at"), rest_total)
        else:
            shown = remaining_seconds(anchor, rest_total)
        if shown <= 0:
            show_rest = False
            rest_already_spent = True
    if show_rest:
        text = (
            f"{base}\n\n"
            f"{ui.ICO_REST} Отдых {format_clock(shown)} из {format_duration(rest_total)}\n"
            "Можно пропустить или сразу идти дальше."
        )
    elif rest_already_spent:
        text = f"{base}\n\n{ui.ICO_REST} Отдых закончился\n\nЧто дальше?"
    else:
        text = f"{base}\n\nЧто дальше?"
    kb = await _after_set_kb(
        target_sets,
        _unique_set_count(logged),
        grip_switch_label=grip_label,
        grip_switch_cb=grip_cb,
        rest_label=format_clock(shown) if show_rest else None,
        show_time_fix=timed,
    )
    if edit:
        await target.edit_text(text, reply_markup=kb)
        sent = target
    else:
        sent = await target.answer(text, reply_markup=kb)
    if show_rest and sent.chat is not None:
        await state.update_data(rest_seconds=rest_total)
        await _start_rest_ticker(
            sent,
            state,
            tg_user_id=int(tg_user_id),
            base=base,
            rest_total=rest_total,
            target_sets=target_sets,
            done_sets=_unique_set_count(logged),
            grip_label=grip_label,
            grip_cb=grip_cb,
            show_time_fix=timed,
            started_at=anchor,
        )


async def _start_rest_ticker(
    message: Message,
    state: FSMContext,
    *,
    tg_user_id: int,
    base: str,
    rest_total: int,
    target_sets: int,
    done_sets: int,
    grip_label: str | None,
    grip_cb: str | None,
    show_time_fix: bool,
    started_at: float | None = None,
) -> None:
    import time

    from app.services.live_timers import remaining_seconds, start_ticker

    started = time.time() if started_at is None else float(started_at)
    box = {"kind": "rest", "started": started, "total": int(rest_total)}

    async def _markup(remain: int):
        return await _after_set_kb(
            target_sets,
            done_sets,
            grip_switch_label=grip_label,
            grip_switch_cb=grip_cb,
            rest_label=format_clock(remain),
            show_time_fix=show_time_fix,
        )

    def _text(remain: int) -> str:
        total = int(box["total"])
        return (
            f"{base}\n\n"
            f"{ui.ICO_REST} Отдых {format_clock(remain)} из {format_duration(total)}\n"
            "Можно пропустить или сразу идти дальше."
        )

    async def _render():
        remain = remaining_seconds(box["started"], int(box["total"]))
        return _text(remain), await _markup(remain)

    async def _on_done():
        done_kb = await _after_set_kb(
            target_sets,
            done_sets,
            grip_switch_label=grip_label,
            grip_switch_cb=grip_cb,
            show_time_fix=show_time_fix,
        )
        done_text = f"{base}\n\n{ui.ICO_REST} Отдых закончился\n\nЧто дальше?"
        try:
            await message.bot.edit_message_text(
                done_text,
                chat_id=message.chat.id,
                message_id=message.message_id,
                reply_markup=done_kb,
            )
        except Exception:
            logger.info("rest timer final edit skipped", exc_info=True)
        if int(box["total"]) > 0:
            try:
                await message.bot.send_message(
                    message.chat.id,
                    f"{ui.ICO_REST} Отдых закончился — можно следующий подход",
                )
            except Exception:
                logger.info("rest timer notify skipped", exc_info=True)

    def _stop() -> bool:
        total = int(box["total"])
        if total <= 0:
            return False
        return remaining_seconds(box["started"], total) <= 0

    await start_ticker(
        message.bot,
        chat_id=message.chat.id,
        user_id=tg_user_id,
        message_id=message.message_id,
        kind="rest",
        box=box,
        render=_render,
        stop_when=_stop,
        on_done=_on_done,
    )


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
    await _show_after_set(
        callback.message,
        state,
        edit=True,
        with_rest=callback.from_user is not None,
        tg_user_id=callback.from_user.id if callback.from_user else None,
    )
    await callback.answer()


def _hold_elapsed(data: dict) -> int:
    raw = data.get("hold_started_at")
    if not raw:
        return 1
    try:
        started = datetime.fromisoformat(str(raw))
    except ValueError:
        return 1
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return min(3600, max(1, int((datetime.now(timezone.utc) - started).total_seconds())))


async def _replace_last_duration(
    target: Message,
    state: FSMContext,
    seconds: int,
    *,
    edit: bool,
) -> None:
    data = await state.get_data()
    logged = list(data.get("logged") or [])
    if not logged:
        await target.answer("Пока нечего править")
        return
    logged[-1]["duration_sec"] = int(seconds)
    logged[-1]["reps"] = 0
    logged[-1]["weight"] = 0.0
    await state.update_data(logged=logged, time_fix=False, draft_weight=0.0, draft_reps=int(seconds))
    await _show_after_set(target, state, edit=edit, with_rest=False)


@router.callback_query(WorkoutSG.timed, F.data == "wo:thold:stop")
async def hold_stop(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None:
        return
    data = await state.get_data()
    if data.get("time_fix"):
        await callback.answer("Напиши секунды или нажми готовое время", show_alert=True)
        return
    await state.update_data(**_finish_stamp(data, force=True))
    await _append_reps_and_continue(
        callback.message,
        state,
        0,
        edit=True,
        from_user_id=callback.from_user.id,
        from_user_name=callback.from_user.full_name or "Athlete",
        duration_sec=_hold_elapsed(data),
    )
    await callback.answer("Записал")


# Old hold messages can still show «⌨️ Ввести секунды». New keyboards omit it;
# a plain number in chat is the way to enter seconds.
@router.callback_query(WorkoutSG.timed, F.data == "wo:thold:manual")
async def hold_manual(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer("Напиши секунды в чат, например 45 или 90", show_alert=True)


@router.callback_query(F.data == "wo:thold:fix")
async def hold_fix(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None:
        return
    data = await state.get_data()
    if not data.get("logged"):
        await callback.answer("Пока нечего править", show_alert=True)
        return
    async with SessionLocal() as session:
        exercise = await resolve_exercise(session, data)
    if exercise is None:
        await callback.answer("Упражнение потеряно", show_alert=True)
        return
    header = _ex_title(exercise.name, data, exercise)
    await _open_timed_hold(
        callback.message,
        state,
        exercise=exercise,
        tg_user_id=callback.from_user.id,
        edit=True,
        header=header,
        fixing=True,
    )
    await callback.answer()


@router.callback_query(WorkoutSG.timed, F.data.startswith("wo:tsec:"))
async def hold_preset(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.message is None or callback.from_user is None:
        return
    try:
        seconds = int(callback.data.rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Не понял секунды", show_alert=True)
        return
    if seconds <= 0 or seconds > 3600:
        await callback.answer("От 1 до 3600 секунд", show_alert=True)
        return
    data = await state.get_data()
    if data.get("time_fix"):
        await _replace_last_duration(callback.message, state, seconds, edit=True)
    else:
        await state.update_data(**_finish_stamp(data, force=True))
        await _append_reps_and_continue(
            callback.message,
            state,
            0,
            edit=True,
            from_user_id=callback.from_user.id,
            from_user_name=callback.from_user.full_name or "Athlete",
            duration_sec=seconds,
        )
    await callback.answer()


@router.message(WorkoutSG.timed)
async def typed_hold_seconds(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    try:
        seconds = int((message.text or "").strip())
        if seconds <= 0 or seconds > 3600:
            raise ValueError
    except ValueError:
        await message.answer("Целое число секунд, например 45 или 90.")
        return
    data = await state.get_data()
    if data.get("time_fix"):
        await _replace_last_duration(message, state, seconds, edit=False)
        return
    await state.update_data(**_finish_stamp(data, force=True))
    await _append_reps_and_continue(
        message,
        state,
        0,
        edit=False,
        from_user_id=message.from_user.id,
        from_user_name=message.from_user.full_name or "Athlete",
        duration_sec=seconds,
    )


@router.callback_query(WorkoutSG.after_set, F.data.startswith("wo:rest:"))
async def rest_controls(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.data is None or callback.message is None or callback.from_user is None:
        return
    action = callback.data.rsplit(":", 1)[-1]
    if action == "noop":
        await callback.answer()
        return
    if action == "skip":
        await _show_after_set(callback.message, state, edit=True, with_rest=False)
        await callback.answer("Отдых пропущен")
        return
    if action == "ready":
        # Inside a superset the rest timer's «готов» still moves to the partner.
        # Another set of this exercise is wo:more; leaving the pair clears that.
        data = await state.get_data()
        async with SessionLocal() as session:
            _label, grip_cb = await _resolve_grip_switch(session, data)
        if grip_cb:
            partner_id = int(grip_cb.rsplit(":", 1)[-1])
            await _flush_logged_and_open_partner(callback, state, partner_id)
            return
        await next_set(callback, state)
        return
    if action not in {"+", "-"}:
        await callback.answer()
        return
    import time

    from app.services.live_timers import (
        REST_STEP_SEC,
        clamp_rest,
        live_box,
        remaining_seconds,
    )

    chat_id = callback.message.chat.id
    user_id = callback.from_user.id
    box = live_box(chat_id, user_id)
    data = await state.get_data()
    total = int((box or {}).get("total") or data.get("rest_seconds") or 90)
    started = float((box or {}).get("started") or time.time())
    delta = REST_STEP_SEC if action == "+" else -REST_STEP_SEC
    new_total = clamp_rest(total + delta)
    elapsed = int(time.time() - started)
    if new_total < elapsed:
        new_total = elapsed
    if box is not None:
        box["total"] = new_total
        box["started"] = started
    await state.update_data(rest_seconds=new_total)
    remain = remaining_seconds(started, new_total)
    if new_total <= 0 or remain <= 0:
        from app.services.live_timers import cancel as cancel_live

        await cancel_live(chat_id, user_id)
        await state.update_data(rest_seconds=0)
        await _show_after_set(callback.message, state, edit=True, with_rest=False)
        if new_total > 0:
            try:
                await callback.message.answer(
                    f"{ui.ICO_REST} Отдых закончился — можно следующий подход"
                )
            except Exception:
                logger.info("rest notify skipped", exc_info=True)
        await callback.answer("Отдых закончился" if new_total else "Без таймера")
        return
    # Refresh the visible clock immediately; the ticker keeps editing afterwards.
    async with SessionLocal() as session:
        exercise = await resolve_exercise(session, data)
        grip_label, grip_cb = await _resolve_grip_switch(session, data)
        timed = is_timed(exercise)
        target_sets = exercise.target_sets if exercise else 3
        name = exercise.name if exercise else "Упражнение"
    logged = data.get("logged") or []
    pair_hint = _pair_hint(grip_label, grip_cb)
    base = f"{_ex_title(name, data)}\n{format_logged_parts(logged)}{pair_hint}"
    text = (
        f"{base}\n\n"
        f"{ui.ICO_REST} Отдых {format_clock(remain)} из {format_duration(new_total)}\n"
        "Можно пропустить или сразу идти дальше."
    )
    kb = await _after_set_kb(
        target_sets,
        _unique_set_count(logged),
        grip_switch_label=grip_label,
        grip_switch_cb=grip_cb,
        rest_label=format_clock(remain),
        show_time_fix=timed,
    )
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        logger.info("rest adjust edit skipped", exc_info=True)
    await callback.answer(format_clock(remain))


@router.callback_query(WorkoutSG.after_set, F.data.startswith("wo:grip:"))
async def switch_superset_grip(callback: CallbackQuery, state: FSMContext) -> None:
    """Flush current logged sets and jump to the paired exercise."""
    if callback.data is None or callback.message is None or callback.from_user is None:
        return
    partner_id = int(callback.data.split(":")[-1])
    await _flush_logged_and_open_partner(callback, state, partner_id)


@router.callback_query(WorkoutSG.after_set, F.data == "wo:ss:off")
async def leave_superset(callback: CallbackQuery, state: FSMContext) -> None:
    """Drop the pair for this workout. Sets, summary rows and the rest clock stay."""
    if callback.message is None or callback.from_user is None:
        return
    data = await state.get_data()
    async with SessionLocal() as session:
        exercise = await resolve_exercise(session, data)
    from app.services.forearm_superset_migrate import norm_pair_key
    from app.services.workout_ui import remember_superset_exit

    pair_key = getattr(exercise, "superset_pair_key", None) if exercise else None
    if not norm_pair_key(pair_key):
        await callback.answer("Это упражнение не в суперсете", show_alert=True)
        return
    logged = list(data.get("logged") or [])
    off = remember_superset_exit(data.get("superset_off"), pair_key)
    await state.update_data(superset_off=off, logged=logged)

    from app.services.live_timers import cancel as cancel_live
    from app.services.live_timers import live_box, rest_clock_anchor

    anchor = rest_clock_anchor(
        live_box(callback.message.chat.id, callback.from_user.id)
    )
    # Stop the old ticker before redrawing. Its closure still has the partner
    # button and would paint it back over the normal keyboard.
    await cancel_live(callback.message.chat.id, callback.from_user.id)
    if anchor:
        started, total = anchor
        await _show_after_set(
            callback.message,
            state,
            edit=True,
            with_rest=True,
            tg_user_id=callback.from_user.id,
            rest_started_at=started,
            rest_total_override=total,
        )
    else:
        await _show_after_set(callback.message, state, edit=True, with_rest=False)
    await callback.answer("Дальше обычный режим. Записанные подходы на месте.")


@router.callback_query(WorkoutSG.after_set, F.data == "wo:more")
async def next_set(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None:
        return
    data = await state.get_data()
    # Same exercise, including inside a superset. The partner is wo:grip only.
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
        timed_hold = is_timed(exercise)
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

    window = _apply_set_window(
        data, count_rest=True, anchor_finish=not timed_hold
    )
    await state.update_data(
        current_set=next_no,
        drop_index=0,
        last_action_at=touch_action_iso(),
        **window,
    )
    await _remember_next_set_started(data.get("session_id"), window.get("set_started_at"))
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
    data = await state.get_data()

    async with SessionLocal() as session:
        exercise = await resolve_exercise(session, data)
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        ex_state = None
        if data.get("exercise_id"):
            ex_state = await _get_state(session, user.id, data["exercise_id"])
        last_reps = ex_state.last_reps if ex_state else None
        last_diff = ex_state.last_difficulty if ex_state else None
        if is_timed(exercise):
            plan_bit = f"\n\n{plan_html}" if plan_html else ""
            header = (
                f"{_ex_title(name, data)}\n{format_logged_parts(logged)}"
                f"{plan_bit}{rest_line(data)}"
            )
            await _open_timed_hold(
                callback.message,
                state,
                exercise=exercise,
                tg_user_id=callback.from_user.id,
                edit=True,
                header=header,
                last_sec=duration_of(last_main) or last_reps,
                difficulty=last_diff,
            )
            await callback.answer()
            return
        if is_bodyweight(exercise):
            await state.update_data(draft_weight=0.0)
            await state.set_state(WorkoutSG.reps)
            data = await state.get_data()
            kb = await _reps_kb_from_data(exercise, data, last_reps)
        else:
            await state.set_state(WorkoutSG.weight)
            data = await state.get_data()
            kb = await _weight_kb_from_data(exercise, ex_state, data)

    plan_bit = f"\n\n{plan_html}" if plan_html else ""
    if is_bodyweight(exercise):
        await callback.message.edit_text(
            f"{_ex_title(name, data)}\n{format_logged_parts(logged)}{plan_bit}\n\n"
            f"{_bw_load_line(data)}{rest_line(data)}\n"
            "Сколько повторений? (или напиши число)",
            reply_markup=kb,
        )
    else:
        await callback.message.edit_text(
            f"{_ex_title(name, data)}\n{format_logged_parts(logged)}{plan_bit}\n\n"
            f"{_set_prompt(data)}{rest_line(data)}\nВыбери вес или напиши число:",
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
        await _upsert_logged_parts(
            session,
            ws,
            exercise_id=ex_id,
            exercise_name=exercise.name,
            logged=logged,
            difficulty=difficulty,
        )

        mains = [p for p in logged if int(p["drop_index"]) == 0]
        work = mains[-1] if mains else logged[-1]
        hold = duration_of(work)
        weight = 0.0 if hold or is_timed(exercise) else float(work["weight"])
        reps = int(hold or 0) if hold or is_timed(exercise) else int(work["reps"])
        sets_count = _unique_set_count(logged)
        if ex_id:
            db_set_rows = await _load_exercise_set_rows(
                session, ws, exercise_id=ex_id, exercise_name=exercise.name
            )
            db_nums = {
                int(s.set_number or 0) for s in db_set_rows if int(s.set_number or 0) > 0
            }
            sets_count = len(db_nums) or sets_count
            ex_state = await _get_state(session, user.id, ex_id)
            if ex_state is None:
                ex_state = UserExerciseState(user_id=user.id, exercise_id=ex_id)
                session.add(ex_state)
            if hold or is_timed(exercise):
                _nxt, _note = suggest_next_duration(
                    exercise=exercise,
                    last_duration=reps or None,
                    difficulty=difficulty,
                    sets_count=sets_count,
                )
                ex_state.working_weight = 0
                ex_state.suggested_weight = None
            else:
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
            ex_state.note = None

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
        # Later partner → earlier partner completes the round, so rest counts.
        # Earlier → later is the other half of the round, not a rest.
        round_rest = (partner.position, partner.id) < (exercise.position, exercise.id)
        partner_timed = bool(getattr(partner, "timed", False))
        session_id = int(ws.id)

    fsm = await state.get_data()
    window = _apply_set_window(
        fsm,
        count_rest=round_rest,
        anchor_finish=round_rest and not partner_timed,
    )
    # Partner card starts a fresh log. The previous exercise is already saved;
    # next_set_started_at is written on that row when the round's rest counts.
    window.pop("logged", None)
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
        **window,
    )
    if round_rest:
        await _remember_next_set_started(session_id, window.get("set_started_at"))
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
    data = await state.get_data()
    async with SessionLocal() as session:
        partner = await session.get(TemplateExercise, partner_id)
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        ex_state_p = await _get_state(session, user.id, partner_id)
        last_reps = ex_state_p.last_reps if ex_state_p else None
        last_diff = ex_state_p.last_difficulty if ex_state_p else None
        if is_timed(partner):
            flush_note = f"{ui.ICO_DONE} {ui.b(from_name)}: {format_logged_parts(logged)}"
            header = (
                f"{flush_note}\n\n{_ex_title(partner_name, data)}\n"
                f"{ui.label_target(_target_label(partner))}{loaded.get('hint') or ''}{now_line}"
            )
            await _open_timed_hold(
                callback.message,
                state,
                exercise=partner,
                tg_user_id=callback.from_user.id,
                edit=True,
                header=header,
                last_sec=last_reps,
                difficulty=last_diff,
            )
            await callback.answer("Следующий хват")
            return
        if is_bodyweight(partner):
            await state.update_data(draft_weight=0.0)
            await state.set_state(WorkoutSG.reps)
            data = await state.get_data()
            kb = await _reps_kb_from_data(partner, data, last_reps)
        else:
            await state.set_state(WorkoutSG.weight)
            data = await state.get_data()
            kb = await _weight_kb_from_data(partner, None, data)

    flush_note = f"{ui.ICO_DONE} {ui.b(from_name)}: {format_logged_parts(logged)}"
    extra = now_line
    pr_line = format_pr_line(pr)
    if pr_line:
        extra += f"\n{ui.label_pr(pr_line)}"
    if plan_html:
        extra += f"\n\n{plan_html}"
    if is_bodyweight(partner):
        await callback.message.edit_text(
            f"{flush_note}\n\n"
            f"{_ex_title(partner_name, data)}\n{ui.label_target(target)}"
            f"{loaded.get('hint') or ''}{extra}"
            f"{rest_line(data)}\n\n{_bw_load_line(data)}\n"
            "Сколько повторений? (или напиши число)",
            reply_markup=kb,
        )
    else:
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
    data = await state.get_data()

    async with SessionLocal() as session:
        exercise = await resolve_exercise(session, data)
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        ex_state = None
        if data.get("exercise_id"):
            ex_state = await _get_state(session, user.id, data["exercise_id"])
        last_reps = ex_state.last_reps if ex_state else None
        if is_timed(exercise):
            header = f"{_ex_title(name, data)}\n{format_logged_parts(logged)}"
            await _open_timed_hold(
                callback.message,
                state,
                exercise=exercise,
                tg_user_id=callback.from_user.id,
                edit=True,
                header=header,
                last_sec=duration_of(last) or last_reps,
            )
            await callback.answer()
            return
        if is_bodyweight(exercise):
            await state.update_data(draft_weight=0.0)
            await state.set_state(WorkoutSG.reps)
            data = await state.get_data()
            kb = await _reps_kb_from_data(exercise, data, last_reps)
            await callback.message.edit_text(
                f"{_ex_title(name, data)}\n{format_logged_parts(logged)}\n\n"
                f"{_bw_load_line(data)}{rest_line(data)}\n"
                "Дроп — сколько повторений? (или напиши число)",
                reply_markup=kb,
            )
        else:
            await state.set_state(WorkoutSG.weight)
            data = await state.get_data()
            kb = await _weight_kb_from_data(exercise, ex_state, data)
            await callback.message.edit_text(
                f"{_ex_title(name, data)}\n{format_logged_parts(logged)}\n\n"
                f"{_set_prompt(data)}{rest_line(data)}\n"
                "Дроп — выбери вес или напиши число:",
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
    sid = data.get("session_id")
    if sid:
        try:
            async with SessionLocal() as session:
                ws = await session.get(WorkoutSession, int(sid))
                if ws and ws.status == SessionStatus.active:
                    exercise = await resolve_exercise(session, data)
                    if exercise:
                        await _delete_logged_part(
                            session,
                            ws,
                            exercise_id=getattr(exercise, "id", None),
                            exercise_name=exercise.name,
                            set_number=int(last["set_number"]),
                            drop_index=int(last["drop_index"]),
                        )
                        await session.commit()
        except Exception:
            logger.exception("undo: failed to delete persisted set")
    if not logged:
        async with SessionLocal() as session:
            exercise = await resolve_exercise(session, data)
            user = await get_or_create_user(
                session, callback.from_user.id, callback.from_user.full_name or "Athlete"
            )
            ex_state = None
            if data.get("exercise_id"):
                ex_state = await _get_state(session, user.id, data["exercise_id"])
            last_reps = ex_state.last_reps if ex_state else None
            data = await state.get_data()
            if is_timed(exercise):
                header = _ex_title(exercise.name, data, exercise)
                await _open_timed_hold(
                    callback.message,
                    state,
                    exercise=exercise,
                    tg_user_id=callback.from_user.id,
                    edit=True,
                    header=header,
                    last_sec=last_reps,
                )
                await callback.answer("Подход отменён")
                return
            if is_bodyweight(exercise):
                await state.update_data(draft_weight=0.0)
                await state.set_state(WorkoutSG.reps)
                data = await state.get_data()
                kb = await _reps_kb_from_data(exercise, data, last_reps)
                await callback.message.edit_text(
                    _reps_screen_text(exercise, data),
                    reply_markup=kb,
                )
            else:
                await state.set_state(WorkoutSG.weight)
                kb = await _weight_kb_from_data(
                    exercise, ex_state, data, float(last["weight"])
                )
                await callback.message.edit_text(
                    f"{_ex_title(exercise.name, data, exercise)}\n"
                    f"{_set_prompt(data)}{rest_line(data)}\nВыбери вес или напиши число:",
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
    pair_hint = _pair_hint(grip_label, grip_cb)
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
    hold = duration_of(work)
    weight = 0.0 if hold else float(work["weight"])
    reps = int(hold or 0) if hold else int(work["reps"])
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
        # Upsert FSM parts (may already be persisted mid-exercise) + stamp difficulty
        await _upsert_logged_parts(
            session,
            ws,
            exercise_id=ex_id,
            exercise_name=exercise.name,
            logged=logged,
            difficulty=difficulty,
        )
        await _set_exercise_difficulty(
            session,
            ws,
            exercise_id=ex_id,
            exercise_name=exercise.name,
            difficulty=difficulty,
        )
        db_rows = await _load_exercise_set_rows(
            session, ws, exercise_id=ex_id, exercise_name=exercise.name
        )
        db_nums = {int(s.set_number or 0) for s in db_rows if int(s.set_number or 0) > 0}
        sets_count = len(db_nums) or sets_count

        slot_id = data.get("replace_slot_id")
        if slot_id and not ex_id:
            set_session_replacement(
                ws,
                original_exercise_id=int(slot_id),
                name=exercise.name,
                archive_id=data.get("replace_archive_id"),
            )

        suggested = weight
        note = "без автопрогрессии"
        if ex_id:
            ex_state = await _get_state(session, user.id, ex_id)
            if ex_state is None:
                ex_state = UserExerciseState(user_id=user.id, exercise_id=ex_id)
                session.add(ex_state)
            if hold or is_timed(exercise):
                _nxt, note = suggest_next_duration(
                    exercise=exercise,
                    last_duration=reps or None,
                    difficulty=difficulty,
                    sets_count=sets_count,
                )
                suggested = 0.0
            else:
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
            if hold or is_timed(exercise):
                ex_state.working_weight = 0
                ex_state.suggested_weight = None
            else:
                ex_state.working_weight = weight
                ex_state.suggested_weight = suggested
            ex_state.last_reps = reps if reps > 0 else None
            ex_state.last_sets = sets_count
            ex_state.last_difficulty = difficulty
            # Session note lives in ExerciseNoteLog; never keep sticky state.note
            ex_state.note = None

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
        std = await get_standard(session, exercise.name)
        before_parts = await best_parts_before_session(
            session,
            user.id,
            exercise.name,
            exclude_session_id=ws.id,
        )
        before_res = None
        if before_parts:
            before_res = evaluate_level(
                exercise_name=exercise.name,
                std=std,
                parts=before_parts,
                body_weight=user.body_weight,
                sex=user.sex,
                target_reps=target_reps,
            )
        level_text = format_level_delta_block(
            before_res, level_res, std=std, sex=user.sex
        )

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
        # Instant PR cue for this exercise
        try:
            max_w = max((float(p.get("weight") or 0) for p in logged), default=0.0)
            if max_w > 0 and before_parts:
                prev_max = max((float(p.get("weight") or 0) for p in before_parts), default=0.0)
                if max_w > prev_max + 1e-6:
                    summary = (
                        f"{ui.ICO_PR} PR · {exercise.name}: {max_w:g} кг "
                        f"(было {prev_max:g})\n\n{summary}"
                    )
            elif max_w > 0 and not before_parts:
                summary = f"{ui.ICO_PR} PR · {exercise.name}: {max_w:g} кг (первый)\n\n{summary}"
        except Exception:
            pass

        await state.update_data(
            exercise_id=None,
            free_exercise=None,
            replace_slot_id=None,
            replace_slot_name=None,
            replace_archive_id=None,
            replace_source_id=None,
            replace_source_name=None,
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
            await state.update_data(session_id=ws.id, free_session=True)
            await _show_free_session_map(
                callback.message,
                state,
                user_id=user.id,
                ws=ws,
                prefix=summary,
                archive_open=False,
                archive_page=0,
            )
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
    elif current == WorkoutSG.timed.state:
        async with SessionLocal() as session:
            exercise = await resolve_exercise(session, data)
        logged = data.get("logged") or []
        if logged:
            await _show_after_set(callback.message, state, edit=True)
            await callback.answer()
            return
        current = WorkoutSG.weight.state
        data = await state.get_data()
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
        data = await state.get_data()
        await callback.message.edit_text(
            _reps_screen_text(exercise, data),
            reply_markup=await _reps_kb_from_data(exercise, data, last_reps),
        )
    elif current == WorkoutSG.difficulty.state:
        await _show_after_set(callback.message, state, edit=True)
    elif current in {WorkoutSG.reps.state, WorkoutSG.custom_reps.state}:
        async with SessionLocal() as session:
            exercise = await resolve_exercise(session, data)
            user = await get_or_create_user(
                session, callback.from_user.id, callback.from_user.full_name or "Athlete"
            )
            ex_state = None
            if data.get("exercise_id"):
                ex_state = await _get_state(session, user.id, data["exercise_id"])
            if is_bodyweight(exercise):
                # BW has no weight screen — back goes to map / after_set
                logged = data.get("logged") or []
                if logged:
                    await state.set_state(WorkoutSG.after_set)
                    target_sets = exercise.target_sets if exercise else 3
                    name = exercise.name if exercise else "Упражнение"
                    grip_label, grip_cb = await _resolve_grip_switch(session, data)
                    pair_hint = _pair_hint(grip_label, grip_cb)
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
                # Fall through to session map below by treating as weight back
                current = WorkoutSG.weight.state
            else:
                await state.set_state(WorkoutSG.weight)
                kb = await _weight_kb_from_data(
                    exercise, ex_state, data, float(data.get("draft_weight") or 20)
                )
                await callback.message.edit_text(
                    f"{_ex_title(exercise.name, data, exercise)}\n"
                    f"{_set_prompt(data)}{rest_line(data)}\nВыбери вес или напиши число:",
                    reply_markup=kb,
                )
                await callback.answer()
                return
        # BW with empty log: fall through to session map
        current = WorkoutSG.weight.state
        data = await state.get_data()

    if current in {WorkoutSG.weight.state, WorkoutSG.custom_weight.state, WorkoutSG.after_set.state}:
        logged = data.get("logged") or []
        if logged and current != WorkoutSG.after_set.state:
            await state.set_state(WorkoutSG.after_set)
            async with SessionLocal() as session:
                exercise = await resolve_exercise(session, data)
                target_sets = exercise.target_sets if exercise else 3
                name = exercise.name if exercise else "Упражнение"
                grip_label, grip_cb = await _resolve_grip_switch(session, data)
            pair_hint = _pair_hint(grip_label, grip_cb)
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
        # Empty log on weight screen: if came from «Найдено» matches — back there
        if await _try_back_to_matches(callback, state, data):
            return
        async with SessionLocal() as session:
            user = await get_or_create_user(
                session, callback.from_user.id, callback.from_user.full_name or "Athlete"
            )
            ws = None
            if data.get("session_id"):
                result = await session.execute(
                    select(WorkoutSession)
                    .where(WorkoutSession.id == data["session_id"])
                    .options(selectinload(WorkoutSession.sets))
                )
                ws = result.scalar_one_or_none()
            template = (
                await load_template_with_exercises(session, ws.template_id)
                if ws and ws.template_id
                else None
            )
            if ws and template:
                await _show_session_map(
                    callback.message,
                    state,
                    user_id=user.id,
                    template=template,
                    ws=ws,
                )
            elif ws and (ws.sets or []):
                await _show_free_session_map(
                    callback.message,
                    state,
                    user_id=user.id,
                    ws=ws,
                    archive_open=False,
                )
            else:
                items = await _visible_archive(session, user)
                await state.set_state(WorkoutSG.pick_archive)
                back = "wo:mode:back" if data.get("build_day") else "wo:mode:other"
                await callback.message.edit_text(
                    "Свободная сессия — упражнение из архива:",
                    reply_markup=workout_archive_kb(items, back_cb=back),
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
        build_day_notice: str | None = None
        # Ensure PR block even if retrospective path skipped (reload sets)
        try:
            from app.services.pr_alerts import detect_session_prs, format_pr_block

            pr_lines = await detect_session_prs(
                session, user_id=user.id, current=ws
            )
            pr_block = format_pr_block(pr_lines)
            if pr_block and pr_block not in text:
                text = f"{text}\n\n{pr_block}"
        except Exception:
            pass

        is_build_day = (ws.notes == "build-day") or bool(data.get("build_day"))
        if is_build_day and (ws.sets or []):
            try:
                settings = get_settings()
                weekday = datetime.now(ZoneInfo(settings.timezone)).weekday()
                # Reload sets for ordered names
                result2 = await session.execute(
                    select(WorkoutSession)
                    .where(WorkoutSession.id == ws.id)
                    .options(selectinload(WorkoutSession.sets))
                )
                ws_fresh = result2.scalar_one()
                build_result = await create_day_template_from_session(
                    session,
                    user=user,
                    ws=ws_fresh,
                    weekday=weekday,
                )
                await session.commit()
                build_day_notice = format_build_day_notice(build_result)
            except Exception:
                import logging

                logging.getLogger("gymflex.workout").exception(
                    "build-day template create failed session=%s", ws.id
                )

        pin_notices: list[str] = []
        try:
            from app.services.working_weight import auto_adjust_after_session

            pin_notices = await auto_adjust_after_session(session, user_id=user.id, ws=ws)
        except Exception:
            import logging

            logging.getLogger("gymflex.workout").exception(
                "working weight auto-adjust failed session=%s", ws.id
            )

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
    done_tail = (
        f"{ui.ICO_DONE} Готово. Сводка уйдёт в общий чат вечером.\n"
        f"Разбор сессии — в {ui.BTN_PROFILE} → ИИ или напиши вопрос тренеру."
    )
    if build_day_notice:
        done_tail = f"{build_day_notice}\n\n{done_tail}"
    if pin_notices:
        done_tail = "\n".join(pin_notices) + f"\n\n{done_tail}"
    await callback.message.answer(
        done_tail,
        reply_markup=main_menu(user=user),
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
    if not session_id:
        await callback.answer("Нет активной тренировки", show_alert=True)
        return
    # Keep mid-exercise sets if user leaves the card without finishing
    try:
        await _persist_current_logged(state)
    except Exception:
        logger.exception("back_to_map: persist logged failed")
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session, callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        result = await session.execute(
            select(WorkoutSession)
            .where(WorkoutSession.id == session_id)
            .options(selectinload(WorkoutSession.sets))
        )
        ws = result.scalar_one_or_none()
        if not ws or ws.status != SessionStatus.active:
            await callback.answer("Сессия не найдена", show_alert=True)
            return
        if template_id:
            template = await load_template_with_exercises(session, template_id)
            if not template:
                await callback.answer("Сессия не найдена", show_alert=True)
                return
            await _show_session_map(
                callback.message,
                state,
                user_id=user.id,
                template=template,
                ws=ws,
            )
        elif ws.sets:
            await _show_free_session_map(
                callback.message,
                state,
                user_id=user.id,
                ws=ws,
            )
        else:
            await callback.answer("Нет активной тренировки", show_alert=True)
            return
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
        ui.confirm_screen(
            title=ui.BTN_RESET_WORKOUT,
            lines=[
                "Удалятся все подходы этой сессии.",
                "Прогресс станет 0.",
                "Шаблон и сессия останутся — можно логировать заново.",
                "Автовеса пересчитаются из завершённых тренировок.",
            ],
        ),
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
        ws.replacements_json = None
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

        items = await _visible_archive(session, user)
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
    await callback.message.answer("Меню:", reply_markup=main_menu(user=user))
    await callback.answer()

