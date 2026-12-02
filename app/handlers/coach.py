from __future__ import annotations

import asyncio
import time

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from app import ui_copy as ui
from app.config import get_settings
from app.db.session import SessionLocal
from app.filters import PrivateChat
from app.keyboards import (
    coach_chat_kb,
    coach_clear_confirm_kb,
    coach_exercises_kb,
    coach_menu_kb,
    coach_prompt_kb,
    main_menu,
)
from app.services.coach_delivery import (
    format_nn_status_line,
    format_prompt_info_text,
    run_coach_and_reply,
)
from app.services.history import list_user_logged_exercises
from app.services.nn_client import NnStatus, get_nn_status, status_label
from app.services.nn_dialog import clear_dialog, dialog_turn_count
from app.services.users import can_open_admin, get_or_create_user
from app.states import CoachSG

router = Router(name="coach")
router.message.filter(PrivateChat())
router.callback_query.filter(PrivateChat())

CHAT_COOLDOWN_SEC = 8


def _profile_on() -> bool:
    return bool(get_settings().coach_profile_enabled)


def _menu_kb(*, online: bool, turns: int = 0):
    return coach_menu_kb(
        online=online, turns=turns, profile_enabled=_profile_on()
    )


async def _coach_home_text(status: NnStatus, *, turns: int = 0) -> str:
    line = format_nn_status_line(status)
    dialog_line = (
        f"Ваш диалог: {turns} реплик (только ваш)."
        if turns
        else "Ваш диалог пуст — только системный промпт."
    )
    actions = (
        f"· «{ui.BTN_COACH_CHAT}» — свободный вопрос по твоим тренировкам\n"
    )
    if _profile_on():
        actions += "· неделя / месяц / упражнение — готовые разборы\n"
    actions += f"· «{ui.BTN_COACH_PROMPT}» — что уходит в модель"
    if status == NnStatus.online:
        return (
            f"{ui.BTN_COACH}\n{line}\n{dialog_line}\n\n"
            "Личный коуч на Gemini. Веса и программу бот сам не меняет — только текст.\n"
            f"{actions}"
        )
    if status == NnStatus.disabled:
        return (
            f"{ui.BTN_COACH}\n{line}\n{dialog_line}\n\n"
            "Вызовы к нейросети отключены (админка или NN_ENABLED=false).\n"
            "Логирование тренировок работает как обычно."
        )
    return (
        f"{ui.BTN_COACH}\n{line}\n{dialog_line}\n\n"
        "Коуч офлайн: нет GEMINI_API_KEY, квота исчерпана или API недоступен.\n"
        "Логирование тренировок работает как обычно."
    )


async def _user_and_turns(telegram_id: int, full_name: str):
    async with SessionLocal() as session:
        user = await get_or_create_user(session, telegram_id, full_name)
        turns = await dialog_turn_count(session, user.id)
        return user, turns


@router.message(F.text == ui.BTN_COACH)
async def coach_menu_msg(message: Message, state: FSMContext) -> None:
    await state.clear()
    if message.from_user is None:
        return
    got = await _user_and_turns(
        message.from_user.id, message.from_user.full_name or "Athlete"
    )
    if got is None:
        await message.answer("Не удалось открыть профиль.")
        return
    user, turns = got
    status = await get_nn_status()
    if not user.onboarding_done and status == NnStatus.online:
        await state.set_state(CoachSG.chatting)
        await state.update_data(chat_last_ts=0)
        await message.answer(
            f"{ui.BTN_COACH_CHAT}\n"
            "Напиши тренеру — он поможет познакомиться и собрать программу.",
            reply_markup=coach_chat_kb(),
        )
        return
    await message.answer(
        await _coach_home_text(status, turns=turns),
        reply_markup=main_menu(user=user),
    )
    await message.answer(
        "Разбор:",
        reply_markup=_menu_kb(online=status == NnStatus.online, turns=turns),
    )


@router.callback_query(F.data == "coach:menu")
@router.callback_query(F.data == "coach:refresh")
async def coach_menu_cb(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None:
        return
    from aiogram.exceptions import TelegramBadRequest

    await callback.answer()
    await state.clear()
    got = await _user_and_turns(
        callback.from_user.id, callback.from_user.full_name or "Athlete"
    )
    turns = got[1] if got else 0
    status = await get_nn_status()
    text = await _coach_home_text(status, turns=turns)
    kb = _menu_kb(online=status == NnStatus.online, turns=turns)
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc):
            raise


@router.callback_query(F.data == "coach:chat")
async def coach_chat_enter(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message is None or callback.from_user is None:
        return
    status = await get_nn_status()
    if status != NnStatus.online:
        got = await _user_and_turns(
            callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        turns = got[1] if got else 0
        await callback.message.edit_text(
            await _coach_home_text(status, turns=turns),
            reply_markup=_menu_kb(online=False, turns=turns),
        )
        await callback.answer("Нейросеть недоступна", show_alert=True)
        return
    await state.set_state(CoachSG.chatting)
    await state.update_data(chat_last_ts=0)
    line = format_nn_status_line(status)
    await callback.message.edit_text(
        f"{ui.BTN_COACH_CHAT}\n{line}\n\n"
        "Пиши свободно — один вопрос за раз.\n"
        f"Постоянные факты о себе — в Профиль → «{ui.BTN_PROFILE_AI}» → "
        f"«{ui.BTN_PROFILE_AI_MEMORY}».\n"
        f"«{ui.BTN_BACK}» — выход из чата.",
        reply_markup=coach_chat_kb(),
    )
    await callback.answer()


async def _maybe_dm_draft_approval(message: Message, text: str) -> bool:
    """Short «остальное да» in a DM draft thread. Does not call the model."""
    from app.db.models import ProgramDraft
    from app.services.program_draft_edit import (
        approval_reply,
        is_draft_approval,
        record_draft_approval,
        resolve_draft_turn,
    )
    from app.services.users import get_or_create_user

    if not is_draft_approval(text) or message.from_user is None:
        return False
    reply_id = (
        int(message.reply_to_message.message_id)
        if message.reply_to_message is not None
        else None
    )
    async with SessionLocal() as session:
        try:
            match = await resolve_draft_turn(
                session,
                chat_id=int(message.chat.id),
                text=text,
                reply_to_message_id=reply_id,
                mentioned=False,
                is_private=True,
            )
        except Exception:
            return False
        if match is None:
            return False
        user = await get_or_create_user(
            session,
            message.from_user.id,
            message.from_user.full_name or "Athlete",
        )
        draft = await session.get(ProgramDraft, int(match.draft_id))
        if draft is None:
            return False
        recorded = await record_draft_approval(
            session, draft=draft, user=user, bot=message.bot
        )
        await session.commit()
        name = draft.name or "вариант"
    await message.answer(
        approval_reply(name, voted=bool(recorded.get("voted"))),
        parse_mode="HTML",
    )
    return True


async def dispatch_coach_chat(
    message: Message,
    state: FSMContext,
    text: str,
    *,
    enter_chat_state: bool = False,
) -> bool:
    """Send free text to kind=chat dialog. Returns False if skipped (cooldown/offline/etc)."""
    if message.from_user is None:
        return False
    text = (text or "").strip()
    if not text:
        return False

    from app.services.coach_ask import maybe_resume_ask_from_message

    # A pending ask_user eats the reply before the per-chat cooldown.
    if await maybe_resume_ask_from_message(message, accept_new_question=True) == "stop":
        return True

    if await _maybe_dm_draft_approval(message, text):
        return True

    data = await state.get_data()
    last_ts = float(data.get("chat_last_ts") or 0)
    now = time.monotonic()
    if last_ts and (now - last_ts) < CHAT_COOLDOWN_SEC:
        wait = int(CHAT_COOLDOWN_SEC - (now - last_ts)) + 1
        await message.answer(f"Подожди ещё {wait} с перед следующим вопросом.")
        return False

    status = await get_nn_status()
    if status != NnStatus.online:
        await message.answer(
            f"{format_nn_status_line(status)}\nЧат недоступен — нейросеть офлайн."
        )
        return False

    draft_match = None
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            message.from_user.id,
            message.from_user.full_name or "Athlete",
        )
        user_id = user.id
        try:
            from app.services.program_draft_edit import resolve_draft_turn

            reply_id = (
                int(message.reply_to_message.message_id)
                if message.reply_to_message is not None
                else None
            )
            draft_match = await resolve_draft_turn(
                session,
                chat_id=int(message.chat.id),
                text=text,
                reply_to_message_id=reply_id,
                mentioned=False,
                is_private=True,
            )
        except Exception:
            draft_match = None
        if not user.onboarding_done:
            # Allow chat for AI onboarding; ensure solo crew exists
            try:
                from app.services.crew import ensure_solo_crew

                await ensure_solo_crew(session, user)
                await session.commit()
            except Exception:
                pass

    if enter_chat_state:
        await state.set_state(CoachSG.chatting)
    await state.update_data(chat_last_ts=now)

    recent_screen: list = []
    try:
        from app.services.chat_tail import recent_chat_tail

        async with SessionLocal() as session:
            recent_screen = await recent_chat_tail(
                session, message.from_user.id, limit=2
            )
    except Exception:
        recent_screen = []

    waiting = await message.answer(f"{ui.ICO_NN} {ui.LABEL_NN_COACH} · старт…")
    asyncio.create_task(
        run_coach_and_reply(
            bot=message.bot,
            chat_id=message.chat.id,
            user_id=user_id,
            kind="chat",
            question=text,
            waiting_message=waiting,
            recent_screen=recent_screen,
            program_draft_id=(
                int(draft_match.draft_id) if draft_match is not None else None
            ),
            user_message_id=int(message.message_id),
        )
    )
    return True


@router.message(
    CoachSG.chatting,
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
async def coach_chat_message(message: Message, state: FSMContext) -> None:
    # Menu taps must not match here — otherwise they are swallowed and
    # admin_home / workout / … never run (first «Админка» press looks dead).
    if message.from_user is None or not (message.text or "").strip():
        return
    text = message.text.strip()
    await dispatch_coach_chat(message, state, text, enter_chat_state=False)


@router.callback_query(F.data == "coach:prompt")
async def coach_prompt_cb(callback: CallbackQuery) -> None:
    if callback.message is None or callback.from_user is None:
        return
    got = await _user_and_turns(
        callback.from_user.id, callback.from_user.full_name or "Athlete"
    )
    turns = got[1] if got else 0
    text = await format_prompt_info_text(turns=turns)
    await callback.message.edit_text(text, reply_markup=coach_prompt_kb())
    await callback.answer()


@router.callback_query(F.data == "coach:clear")
async def coach_clear_ask(callback: CallbackQuery) -> None:
    if callback.message is None:
        return
    await callback.message.edit_text(
        ui.confirm_screen(
            title=f"{ui.ICO_NN} Очистить диалог с нейросетью?",
            lines=[
                "Удалится история реплик.",
                "Останется системный промпт",
                "(подставится заново при следующем запросе).",
            ],
            footer="Чужие диалоги и тренировки не трогаются.",
        ),
        reply_markup=coach_clear_confirm_kb(),
    )
    await callback.answer()


@router.callback_query(F.data == "coach:clearok")
async def coach_clear_ok(callback: CallbackQuery) -> None:
    if callback.message is None or callback.from_user is None:
        return
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        deleted = await clear_dialog(session, user.id)
    status = await get_nn_status()
    await callback.message.edit_text(
        f"Диалог очищен ({deleted} реплик).\n\n"
        + await _coach_home_text(status, turns=0),
        reply_markup=_menu_kb(online=status == NnStatus.online, turns=0),
    )
    await callback.answer("Очищено")


async def _start_kind(callback: CallbackQuery, kind: str) -> None:
    if callback.from_user is None or callback.message is None:
        return
    if not _profile_on():
        await callback.answer(
            "Личные разборы пока выключены (экономия квоты)",
            show_alert=True,
        )
        return
    status = await get_nn_status()
    if status != NnStatus.online:
        got = await _user_and_turns(
            callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        turns = got[1] if got else 0
        await callback.message.edit_text(
            await _coach_home_text(status, turns=turns),
            reply_markup=_menu_kb(online=False, turns=turns),
        )
        await callback.answer("Нейросеть недоступна", show_alert=True)
        return

    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        user_id = user.id

    await callback.message.edit_text(
        f"{ui.ICO_NN} Готовлю разбор ({kind})…"
    )
    await callback.answer()
    asyncio.create_task(
        run_coach_and_reply(
            bot=callback.bot,
            chat_id=callback.message.chat.id,
            user_id=user_id,
            kind=kind,
            waiting_message=callback.message,
        )
    )


@router.callback_query(F.data == "coach:week")
async def coach_week(callback: CallbackQuery) -> None:
    await _start_kind(callback, "week")


@router.callback_query(F.data == "coach:month")
async def coach_month(callback: CallbackQuery) -> None:
    await _start_kind(callback, "month")


async def _exercise_items(user_id: int) -> list[tuple[int, str]]:
    """Same pool as History: only exercises from finished workouts."""
    async with SessionLocal() as session:
        return await list_user_logged_exercises(session, user_id)


@router.callback_query(F.data == "coach:exlist")
@router.callback_query(F.data.startswith("coach:expage:"))
async def coach_ex_list(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not _profile_on():
        await callback.answer(
            "Личные разборы пока выключены (экономия квоты)",
            show_alert=True,
        )
        return
    status = await get_nn_status()
    if status != NnStatus.online:
        got = await _user_and_turns(
            callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        turns = got[1] if got else 0
        await callback.message.edit_text(
            await _coach_home_text(status, turns=turns),
            reply_markup=_menu_kb(online=False, turns=turns),
        )
        await callback.answer("Нейросеть недоступна", show_alert=True)
        return

    page = 0
    if callback.data.startswith("coach:expage:"):
        try:
            page = int(callback.data.split(":")[-1])
        except ValueError:
            page = 0

    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        user_id = user.id

    items = await _exercise_items(user_id)
    if not items:
        await callback.message.edit_text(
            f"{ui.BTN_COACH_EXERCISE}\n\n"
            "Пока пусто — сюда попадают только упражнения из "
            f"завершённых тренировок (как в «{ui.BTN_HISTORY}»).\n\n"
            f"Дологируй подходы и нажми «{ui.BTN_FINISH_WORKOUT}». "
            "Отмена и сброс не считаются.",
            reply_markup=_menu_kb(online=True),
        )
        await callback.answer()
        return

    await callback.message.edit_text(
        f"{ui.BTN_COACH_EXERCISE}\n"
        "Из завершённых тренировок — выбери упражнение:",
        reply_markup=coach_exercises_kb(items, page=page),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("coach:e:"))
async def coach_exercise(callback: CallbackQuery) -> None:
    if callback.from_user is None or callback.message is None or callback.data is None:
        return
    if not _profile_on():
        await callback.answer(
            "Личные разборы пока выключены (экономия квоты)",
            show_alert=True,
        )
        return
    try:
        ex_id = int(callback.data.split(":")[-1])
    except ValueError:
        await callback.answer("Некорректное упражнение")
        return

    status = await get_nn_status()
    if status != NnStatus.online:
        got = await _user_and_turns(
            callback.from_user.id, callback.from_user.full_name or "Athlete"
        )
        turns = got[1] if got else 0
        await callback.message.edit_text(
            await _coach_home_text(status, turns=turns),
            reply_markup=_menu_kb(online=False, turns=turns),
        )
        await callback.answer("Нейросеть недоступна", show_alert=True)
        return

    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        user_id = user.id

    items = await _exercise_items(user_id)
    name = next((n for i, n in items if i == ex_id), f"#{ex_id}")

    await callback.message.edit_text(
        f"{ui.ICO_NN} Совет по «{name}»…"
    )
    await callback.answer()
    asyncio.create_task(
        run_coach_and_reply(
            bot=callback.bot,
            chat_id=callback.message.chat.id,
            user_id=user_id,
            kind="exercise",
            focus_exercise_id=ex_id,
            focus_exercise_name=name,
            waiting_message=callback.message,
        )
    )
