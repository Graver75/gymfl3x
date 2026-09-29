"""Catch-all: unexpected private text → coach chat; non-text → restore menu."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from app import ui_copy as ui
from app.db.session import SessionLocal
from app.filters import PrivateChat
from app.handlers.coach import dispatch_coach_chat
from app.keyboards import main_menu
from app.middlewares.menu_reset import MAIN_MENU_TEXTS
from app.services.users import get_or_create_user

router = Router(name="fallback")
router.message.filter(PrivateChat())


@router.message(F.text)
async def unexpected_text_to_coach(message: Message, state: FSMContext) -> None:
    if message.from_user is None:
        return
    text = (message.text or "").strip()
    if not text or text in MAIN_MENU_TEXTS:
        return
    # Slash commands have their own handlers; don't send leftovers to the coach.
    if text.startswith("/"):
        return

    cur = await state.get_state()
    if cur and str(cur).startswith("OnboardingSG:"):
        await message.answer(
            "Сейчас идёт онбординг — ответь на последний вопрос "
            "или нажми /start, чтобы начать заново."
        )
        return

    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            message.from_user.id,
            message.from_user.full_name or "Athlete",
        )
        if not user.onboarding_done:
            await message.answer("Сначала пройди онбординг: нажми /start")
            return

    await dispatch_coach_chat(
        message,
        state,
        text,
        enter_chat_state=cur is None,
    )


@router.message()
async def restore_menu_fallback(message: Message, state: FSMContext) -> None:
    """Stickers / photos / empty: restore reply keyboard, do not call NN."""
    if message.from_user is None:
        return
    # Admin machine-photo FSM handles photos; don't steal them.
    cur = await state.get_state()
    if cur and (
        cur.startswith("AdminSG:machine_photo")
        or cur == "WorkoutSG:replace_photo_wait"
        or cur == "WorkoutSG:pick_archive"
    ):
        return
    if cur and str(cur).startswith("OnboardingSG:"):
        await message.answer(
            "Сейчас онбординг — ответь текстом на вопрос "
            "(или /start заново)."
        )
        return
    if (message.text or "") in MAIN_MENU_TEXTS:
        return
    async with SessionLocal() as session:
        user = await get_or_create_user(
            session,
            message.from_user.id,
            message.from_user.full_name or "Athlete",
        )
        if not user.onboarding_done:
            await message.answer("Сначала пройди онбординг: нажми /start")
            return
        name = user.display_name
    await message.answer(
        f"{ui.ICO_WAVE} {ui.b(name)}, жми кнопки меню внизу "
        "или напиши вопрос тренеру текстом.",
        reply_markup=main_menu(user=user),
    )
