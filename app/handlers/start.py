from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.filters import CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from app import ui_copy as ui
from app.db.models import TrainingPhase
from app.db.session import SessionLocal
from app.filters import PrivateChat
from app.keyboards import main_menu, onboarding_sex_kb, skip_kb
from app.middlewares.menu_reset import MAIN_MENU_TEXTS
from app.services.progression import PHASE_LABELS
from app.services.user_actions import log_action
from app.services.users import apply_onboarding, default_short_code, get_or_create_user
from app.states import OnboardingSG

router = Router(name="start")
router.message.filter(PrivateChat())
router.callback_query.filter(PrivateChat())

logger = logging.getLogger("gymflex.start")

_ONB_REQUIRED = ("display_name", "body_weight")


def _phase_label(phase: object) -> str:
    if isinstance(phase, TrainingPhase):
        return PHASE_LABELS.get(phase, str(phase.value))
    try:
        return PHASE_LABELS.get(TrainingPhase(str(phase)), str(phase))
    except Exception:
        return str(phase or "—")


async def _onboarding_done_welcome(message: Message, user) -> None:
    sex_label = "Ж" if user.sex == "female" else ("М" if user.sex == "male" else "—")
    text = (
        f"{ui.ICO_DONE} Готово!\n"
        f"В сводках и у тренера — как {ui.b(user.display_name)}.\n"
        f"Короткий код {ui.b(user.short_code)} "
        f"(админка/теннис; сменить в {ui.BTN_PROFILE})\n"
        f"Пол для уровней: {ui.b(sex_label)}\n"
        f"Фаза прогрессии: {_phase_label(user.phase)}\n\n"
        "• медовый месяц (&lt;6 мес) — быстрее поднимаем вес\n"
        "• средний (6–18) — умеренно\n"
        "• плато (&gt;18) — сначала повторы, потом вес\n\n"
        f"Фазу и пол можно сменить в {ui.BTN_PROFILE}.\n\n"
        f"{ui.b('Тусовка')}\n"
        "Добавь этого бота в чат друзей из зала — вечером будет общая сводка.\n"
        "Или попроси админа тусовки синхронизировать состав.\n\n"
        "Команды: /today /program /profile"
    )
    kb = main_menu(user=user)
    try:
        await message.answer(text, reply_markup=kb)
    except Exception:
        logger.exception("onboarding welcome failed")
        try:
            await message.answer(
                f"{ui.ICO_DONE} Онбординг сохранён. Меню внизу.",
                reply_markup=kb,
            )
        except Exception:
            logger.exception("onboarding welcome fallback failed")


async def _bail_if_already_onboarded(message: Message, state: FSMContext) -> bool:
    """If profile is done but FSM still in onboarding — restore menu and stop."""
    if message.from_user is None:
        return True
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            message.from_user.id,
            message.from_user.full_name or "Athlete",
        )
        done = bool(user.onboarding_done)
        name = user.display_name
    if not done:
        return False
    await state.clear()
    if (message.text or "") not in MAIN_MENU_TEXTS:
        await message.answer(
            f"{ui.ICO_WAVE} {ui.b(name)}, онбординг уже пройден. Меню внизу.",
            reply_markup=main_menu(user=user),
        )
    return True


async def _bail_callback_if_done(callback: CallbackQuery, state: FSMContext) -> bool:
    if callback.from_user is None:
        return True
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            callback.from_user.id,
            callback.from_user.full_name or "Athlete",
        )
        done = bool(user.onboarding_done)
    if not done:
        return False
    await state.clear()
    await callback.answer("Онбординг уже пройден", show_alert=True)
    if callback.message:
        await callback.message.answer(
            f"{ui.ICO_WAVE} Меню внизу.",
            reply_markup=main_menu(user=user),
        )
    return True


async def _restart_onboarding(message: Message, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(OnboardingSG.display_name)
    await message.answer(
        f"{ui.ICO_WAVE} Привет! Это {ui.b('Gymflex')} — бот для логов в качалке.\n\n"
        f"{ui.b('Сначала онбординг.')} Как тебя называть?"
    )


async def _start_chat_onboarding(message: Message, state: FSMContext, user) -> None:
    """Skip form: ensure solo crew, open coach chat, let the agent greet."""
    from app.keyboards import coach_chat_kb, main_menu
    from app.services.coach_delivery import run_coach_and_reply
    from app.services.crew import ensure_solo_crew
    from app.states import CoachSG

    async with SessionLocal() as session:
        db_user = await get_or_create_user(
            session,
            message.from_user.id,  # type: ignore[union-attr]
            message.from_user.full_name or "Athlete",  # type: ignore[union-attr]
        )
        await ensure_solo_crew(session, db_user)
        await session.commit()
        user_id = db_user.id

    await state.clear()
    await state.set_state(CoachSG.chatting)
    await state.update_data(chat_last_ts=0)
    await message.answer(
        f"{ui.ICO_WAVE} Привет! Это {ui.b('Gymflex')}.\n"
        "Напиши что угодно тренеру — он поможет собрать программу.\n"
        "Или ответь ниже — я начну знакомство.",
        reply_markup=main_menu(user=user),
    )
    await message.answer(
        f"{ui.BTN_COACH_CHAT}\nПиши свободно — один вопрос за раз.",
        reply_markup=coach_chat_kb(),
    )
    import asyncio

    waiting = await message.answer(f"{ui.ICO_NN} {ui.LABEL_NN_COACH} · старт…")
    asyncio.create_task(
        run_coach_and_reply(
            bot=message.bot,
            chat_id=message.chat.id,
            user_id=user_id,
            kind="chat",
            question=(
                "[система] Новый пользователь только что зашёл в бота. "
                "Поприветствуй коротко, узнай имя и цель, предложи собрать программу. "
                "Не устраивай длинный допрос."
            ),
            waiting_message=waiting,
        )
    )


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext, command: CommandObject) -> None:
    if message.from_user is None:
        return

    try:
        async with SessionLocal() as session:
            user = await get_or_create_user(
                session,
                message.from_user.id,
                message.from_user.full_name or message.from_user.username or "Athlete",
            )
            done = bool(user.onboarding_done)
            display_name = user.display_name
            short_code = user.short_code
            phase = user.phase
    except Exception:
        logger.exception("cmd_start get_or_create_user failed")
        await message.answer("Не удалось открыть профиль. Попробуй /start ещё раз.")
        return

    payload = (command.args or "").strip()
    if done:
        await state.clear()
        text = (
            f"{ui.ICO_WAVE} Привет, {ui.b(display_name)}!\n"
            f"Фаза: {ui.b(_phase_label(phase))}\n\n"
            "Кнопки меню внизу — /start каждый раз не нужен."
        )
        await message.answer(text, reply_markup=main_menu(user=user))
        from app.middlewares.crew_sync import schedule_crew_sync

        schedule_crew_sync(message.bot, message.from_user.id, force=True)
        if payload == "workout":
            from app.handlers.workout import start_workout_from_deeplink

            try:
                await start_workout_from_deeplink(message, state)
            except Exception:
                logger.exception("deeplink workout failed")
                await message.answer(
                    f"Жми «{ui.b(ui.BTN_WORKOUT)}», чтобы начать лог."
                )
        return

    # New user: AI chat onboarding when coach is online; else classic form
    try:
        from app.services.nn_client import NnStatus, get_nn_status

        nn_status = await get_nn_status()
    except Exception:
        nn_status = None
    if nn_status == NnStatus.online:
        await _start_chat_onboarding(message, state, user)
        return

    # Mid-flow /start → soft restart (fresh answers)
    await _restart_onboarding(message, state)


@router.message(StateFilter(OnboardingSG), F.text.in_(MAIN_MENU_TEXTS))
async def onb_block_menu(message: Message, state: FSMContext) -> None:
    """Menu taps must not steal onboarding (middleware also keeps FSM)."""
    if await _bail_if_already_onboarded(message, state):
        return
    cur = await state.get_state()
    hint = "ответь на вопрос выше"
    if cur == OnboardingSG.sex.state:
        hint = "выбери пол кнопками ниже"
        await message.answer(
            f"Сначала закончи онбординг — {hint}.",
            reply_markup=onboarding_sex_kb(),
        )
        return
    if cur == OnboardingSG.height.state:
        await message.answer(
            f"Сначала закончи онбординг — укажи рост или нажми «{ui.BTN_SKIP}».",
            reply_markup=skip_kb(),
        )
        return
    await message.answer(
        f"Сначала закончи онбординг — {hint}.\n"
        "Или /start, чтобы начать заново."
    )


@router.message(OnboardingSG.display_name)
async def onb_name(message: Message, state: FSMContext) -> None:
    if await _bail_if_already_onboarded(message, state):
        return
    name = (message.text or "").strip()
    if name.startswith("/"):
        await message.answer("Напиши имя текстом, без команды.")
        return
    if len(name) < 1:
        await message.answer("Нужно имя.")
        return
    await state.update_data(display_name=name[:64])
    await state.set_state(OnboardingSG.age)
    await message.answer("Сколько тебе полных лет? Числом, например 28.")


@router.message(OnboardingSG.age)
async def onb_age(message: Message, state: FSMContext) -> None:
    if await _bail_if_already_onboarded(message, state):
        return
    raw = (message.text or "").strip().replace(",", ".")
    try:
        age = int(float(raw))
        if not (10 <= age <= 100):
            raise ValueError
    except ValueError:
        await message.answer("Возраст числом от 10 до 100.")
        return
    await state.update_data(age=age)
    await state.set_state(OnboardingSG.body_weight)
    await message.answer("Вес тела в кг (например 78 или 78.5):")


@router.message(OnboardingSG.body_weight)
async def onb_weight(message: Message, state: FSMContext) -> None:
    if await _bail_if_already_onboarded(message, state):
        return
    raw = (message.text or "").strip().lower().replace(",", ".")
    raw = raw.replace("кг", "").replace("kg", "").strip()
    try:
        weight = float(raw)
        if not (30 < weight < 300):
            raise ValueError
    except ValueError:
        await message.answer("Введи нормальный вес, например 80.")
        return
    await state.update_data(body_weight=weight)
    await state.set_state(OnboardingSG.height)
    await message.answer("Рост в см (опционально):", reply_markup=skip_kb())


async def _ask_sex(message: Message, state: FSMContext) -> None:
    await state.set_state(OnboardingSG.sex)
    await message.answer(
        "Пол (для шкалы силы М/Ж):",
        reply_markup=onboarding_sex_kb(),
    )


@router.callback_query(OnboardingSG.height, F.data == "onb:skip_height")
async def onb_skip_height(callback: CallbackQuery, state: FSMContext) -> None:
    if await _bail_callback_if_done(callback, state):
        return
    await state.update_data(height_cm=None)
    if callback.message:
        await _ask_sex(callback.message, state)
    try:
        await callback.answer()
    except Exception:
        pass


@router.message(OnboardingSG.height)
async def onb_height(message: Message, state: FSMContext) -> None:
    if await _bail_if_already_onboarded(message, state):
        return
    text = (message.text or "").strip().lower()
    if text in {"-", "skip", "пропустить", "нет", ui.BTN_SKIP.lower()}:
        height = None
    else:
        raw = text.replace(",", ".").replace("см", "").replace("cm", "").strip()
        try:
            height = float(raw)
            if not (120 < height < 250):
                raise ValueError
        except ValueError:
            await message.answer(
                "Рост в см (например 178) или нажми «Пропустить».",
                reply_markup=skip_kb(),
            )
            return
    await state.update_data(height_cm=height)
    await _ask_sex(message, state)


@router.callback_query(OnboardingSG.sex, F.data.startswith("onb:sex:"))
async def onb_sex(callback: CallbackQuery, state: FSMContext) -> None:
    if await _bail_callback_if_done(callback, state):
        return
    if callback.data is None:
        return
    sex = callback.data.split(":")[-1]
    if sex not in {"male", "female"}:
        await callback.answer("Выбери М или Ж", show_alert=True)
        return
    await state.update_data(sex=sex)
    await state.set_state(OnboardingSG.experience)
    if callback.message:
        await callback.message.answer(
            "Сколько месяцев уже занимаешься? Числом, например 3 или 24."
        )
    try:
        await callback.answer("Ок")
    except Exception:
        pass


@router.message(OnboardingSG.sex)
async def onb_sex_text(message: Message, state: FSMContext) -> None:
    """Typed answer instead of buttons — guide back to keyboard."""
    if await _bail_if_already_onboarded(message, state):
        return
    text = (message.text or "").strip().lower()
    mapped = None
    if text in {"м", "муж", "мужской", "male", "m"}:
        mapped = "male"
    elif text in {"ж", "жен", "женский", "female", "f"}:
        mapped = "female"
    if mapped:
        await state.update_data(sex=mapped)
        await state.set_state(OnboardingSG.experience)
        await message.answer(
            "Сколько месяцев уже занимаешься? Числом, например 3 или 24."
        )
        return
    await message.answer(
        "Выбери пол кнопками ниже (или напиши М / Ж):",
        reply_markup=onboarding_sex_kb(),
    )


@router.message(OnboardingSG.experience)
async def onb_experience(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    if await _bail_if_already_onboarded(message, state):
        return
    raw = (message.text or "").strip().lower().replace(",", ".")
    for junk in ("мес", "месяц", "месяца", "месяцев", "m", "mo"):
        raw = raw.replace(junk, "")
    raw = raw.strip()
    try:
        months = int(float(raw))
        if months < 0 or months > 600:
            raise ValueError
    except ValueError:
        await message.answer("Целое число месяцев, например 8.")
        return

    data = await state.get_data()
    missing = [k for k in _ONB_REQUIRED if not data.get(k)]
    if missing:
        await message.answer(
            "Данные онбординга сбились. Начни заново: /start"
        )
        await state.clear()
        return
    if data.get("sex") not in {"male", "female"}:
        await _ask_sex(message, state)
        return

    try:
        async with SessionLocal() as session:
            user = await get_or_create_user(
                session,
                message.from_user.id,
                message.from_user.full_name or "Athlete",
            )
            display_name = str(data["display_name"])
            user = await apply_onboarding(
                session,
                user,
                display_name=display_name,
                short_code=default_short_code(display_name),
                body_weight=float(data["body_weight"]),
                height_cm=data.get("height_cm"),
                experience_months=months,
                sex=data.get("sex"),
                age=data.get("age"),
            )
            uid = user.id
            short_code = user.short_code
    except Exception:
        logger.exception("apply_onboarding failed tg=%s", message.from_user.id)
        await message.answer(
            "Не удалось сохранить профиль. Попробуй ещё раз число месяцев "
            "или /start заново."
        )
        return

    await log_action(uid, "onboarding.done", detail=short_code)
    await state.clear()
    await _onboarding_done_welcome(message, user)
    from app.middlewares.crew_sync import schedule_crew_sync

    schedule_crew_sync(message.bot, message.from_user.id, force=True)
