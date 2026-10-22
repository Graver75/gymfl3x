from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from app.filters import PrivateChat
from app.services import pd_consent as pd
from app.services.user_actions import log_action

router = Router(name="privacy")
router.message.filter(PrivateChat())
router.callback_query.filter(PrivateChat())


async def _uid_for(telegram_id: int) -> int | None:
    """users.id if the user row exists — without creating it."""
    from sqlalchemy import select

    from app.db.models import User
    from app.db.session import SessionLocal

    async with SessionLocal() as session:
        res = await session.execute(select(User.id).where(User.telegram_id == telegram_id))
        return res.scalar_one_or_none()


@router.message(Command("privacy"))
async def cmd_privacy(message: Message) -> None:
    if message.from_user is None:
        return
    active = await pd.has_consent(message.from_user.id)
    status = (
        f"✅ Согласие дано (версия {pd.CONSENT_VERSION})."
        if active
        else "⚠️ Согласие не дано — бот не хранит и не обрабатывает твои данные."
    )
    await message.answer(
        f"🔒 <b>Персональные данные</b>\n\n{status}\n\n"
        "Здесь можно прочитать документы и отозвать согласие.",
        reply_markup=pd.privacy_kb(active),
    )


@router.callback_query(F.data.in_({pd.CB_DOC_POLICY, pd.CB_DOC_CONSENT}))
async def send_doc(callback: CallbackQuery) -> None:
    if callback.message is None:
        return
    path = pd.DOC_POLICY if callback.data == pd.CB_DOC_POLICY else pd.DOC_CONSENT
    caption = (
        "Политика обработки персональных данных"
        if callback.data == pd.CB_DOC_POLICY
        else "Согласие на обработку персональных данных"
    )
    await callback.message.answer_document(
        BufferedInputFile(pd.read_doc(path), filename=path.name.replace(".md", ".txt")),
        caption=caption,
    )
    await callback.answer()


@router.callback_query(F.data == pd.CB_YES)
async def consent_yes(callback: CallbackQuery) -> None:
    if callback.from_user is None:
        return
    await pd.record_consent(callback.from_user.id)
    uid = await _uid_for(callback.from_user.id)
    if uid is not None:
        await log_action(uid, "pd.consent", detail=pd.CONSENT_VERSION)
    await callback.answer("Согласие сохранено")
    if callback.message is not None:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await callback.message.answer(
            f"{pd.ACCEPTED_TEXT}\n\nПродолжаем — отправь /start."
            if uid is None
            else f"{pd.ACCEPTED_TEXT}\n\nМожно пользоваться ботом как обычно."
        )


@router.callback_query(F.data == pd.CB_NO)
async def consent_no(callback: CallbackQuery) -> None:
    await callback.answer()
    if callback.message is not None:
        await callback.message.answer(pd.DECLINED_TEXT)


@router.callback_query(F.data == pd.CB_REVOKE)
async def revoke_ask(callback: CallbackQuery) -> None:
    await callback.answer()
    if callback.message is not None:
        await callback.message.answer(
            "Отозвать согласие?\n\n"
            "Бот сразу перестанет обрабатывать твои данные и будет показывать только "
            "запрос согласия. Сами данные будут удалены в течение 30 дней "
            "(или раньше — по запросу оператору, контакты в Политике).",
            reply_markup=pd.revoke_confirm_kb(),
        )


@router.callback_query(F.data == pd.CB_REVOKE_CANCEL)
async def revoke_cancel(callback: CallbackQuery) -> None:
    await callback.answer("Ок, ничего не меняю")
    if callback.message is not None:
        try:
            await callback.message.delete()
        except Exception:
            pass


@router.callback_query(F.data == pd.CB_REVOKE_OK)
async def revoke_ok(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user is None:
        return
    await pd.revoke_consent(callback.from_user.id)
    await state.clear()
    uid = await _uid_for(callback.from_user.id)
    if uid is not None:
        await log_action(uid, "pd.revoke", detail=pd.CONSENT_VERSION)
    # Сообщаем админам, чтобы удалили данные вручную (автоудаления пока нет).
    try:
        from app.config import get_settings

        for admin_id in get_settings().admin_telegram_ids:
            await callback.bot.send_message(
                admin_id,
                f"🔒 Отзыв согласия на ПДн: telegram_id={callback.from_user.id}, "
                f"users.id={uid}. Удалить данные в течение 30 дней.",
            )
    except Exception:
        pass
    await callback.answer("Согласие отозвано")
    if callback.message is not None:
        await callback.message.answer(
            "🚫 Согласие отозвано. Я больше не обрабатываю твои данные; "
            "они будут удалены в течение 30 дней.\n"
            "Вернуться — /privacy → «Согласен»."
        )
